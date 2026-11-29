# KelpieGene 0.1.0rc1 brings ARM64 portability, memory budgets, and Kairyu tool bindings to BRAKER4

`KelpieGene` (`0.1.0rc1`) is Kairyu Bio's `Canidae` downstream flavor of [`Gaius-Augustus/BRAKER4`](https://github.com/Gaius-Augustus/BRAKER4) (`main` commit `04eeedbdabe3148504f02dfe1fc8bd97ae6286f5`, latest tag `v0.8.1-beta`, `MIT` license). It preserves BRAKER4's Snakemake workflow structure and gene-prediction mathematics without alteration, while fixing macOS/ARM64 portability defects, bounding RAM and scratch consumption on `8-16 GiB` workstations, and dispatching bioinformatics tools to native Kairyu Bio ARM64 binaries when installed.

## External GeneMark license boundary

`GeneMark` (`GeneMark-ES`, `GeneMark-ET`, `GeneMark-EP+`, `GeneMark-ETP`, `gmes_petap.pl`, `gmetp.pl`, `gmhmme3`, `~/.gm_key`) carries an academic-only, non-commercial, no-redistribution license. `KelpieGene` **never** downloads, vendors, copies, or bundles any `GeneMark` code, binary, container, or license key.

- `kelpiegene --doctor` reports whether an external `GeneMark` installation and `~/.gm_key` are detected and passes cleanly with instructions if absent.
- `kelpiegene plan --dry-run` validates the full BRAKER4 Snakemake DAG without `GeneMark`.
- `kelpiegene run` refuses live GeneMark execution if external `GeneMark` is missing, unless `--dry-run` or `--genemark-free` is passed for validation or AUGUSTUS-focused targets.
- To run full `GeneMark` stages, obtain a licensed installation directly from Georgia Tech (`http://topaz.gatech.edu/GeneMark/`), install `~/.gm_key`, and export `GENEMARK_PATH=/path/to/genemark/bin`.

## Key additions over stock BRAKER4

- **Kairyu CLI (`kelpiegene` / `python3 -m kelpiegene` / `bin/kelpiegene`)**:
  - `--doctor [--json]`: Audits host OS and CPU architecture (`arm64` vs `x86_64`), physical RAM (`sysctl` + `vm_stat` on macOS, `/proc/meminfo` + `cgroup v2`/`v1` on Linux), free scratch disk, Snakemake availability, native Kairyu Bio binaries vs upstream tools, and external `GeneMark` preflight status.
  - `--memory-budget <auto|BYTES|512M|4G>` and `--scratch-budget <auto|BYTES|2G>`: Computes Kairyu `MemoryTier` caps (`8GiB`, `16GiB`, `32GiB`, `64GiB+`), generates a Snakemake 8 profile (`config.yaml`) with bounded `cores`, `mem_mb`, `disk_mb`, and per-rule resource caps, disables `/dev/shm` pressure on `8-16 GiB` and macOS hosts, and scales `augustus_chunksize` cleanly.
  - **Kairyu native `PATH` shim layer**: Resolves installed Kairyu Bio tools (`briardgene` -> `augustus`, `vizslaprot` -> `miniprot`, `spitzgff` -> `gffread`, `colliebam` -> `samtools`, `sheltiebed` -> `bedtools`, `pumimask` -> `RepeatMasker`, `mudirepeat` -> `RepeatModeler`, `tollertr` -> `trf`, `whippetmap` -> `minimap2`, `rmblastn`) with automatic fallback to upstream binaries and `--memory-budget` forwarding where supported, plus a portable Python `fcntl.flock` shim when the host lacks `flock`.
- **Concrete macOS / ARM64 portability fixes in BRAKER4 rules and scripts**:
  - Fixed `scripts/tmp_dir.sh` (`need_gb` now falls back from GNU `stat -L -c %s` to BSD `stat -L -f %z`).
  - Fixed `scripts/run_varus_wrapper.sh` (replaced GNU `realpath -s`, guarded empty arrays for Bash `3.2` under `set -u`, and stripped BSD `wc -l` leading spaces).
  - Fixed `scripts/spaln_dispatcher.py` (added `ps -ax -o pgid=,time=` fallback when `/proc` is absent so the stall watchdog works on macOS).
  - Replaced `10` GNU `sed -i` calls with portable `perl -pi -e`, `12` GNU `grep -oP` calls with portable `perl -ne`, `67` `readlink -f` calls (which fail on unwritten targets under macOS BSD `readlink`) with `python3` `os.path.realpath`, and guarded `flock` calls across `32` rule files.
  - Added `osx-arm64` to `pixi.toml` and added `BRAKER4_SINGLE_THREAD_MIN_MEM_MB` override support to `Snakefile`.

## Quick start

```bash
# Audit host RAM, tools, and external GeneMark preflight
python3 -m kelpiegene --doctor --memory-budget auto

# Validate a resource-bounded Snakemake DAG dry-run (no GeneMark required)
python3 -m kelpiegene plan --config config.ini --memory-budget 4G --dry-run

# Run with an installed Kairyu Bio binary directory
python3 -m kelpiegene --doctor --kairyu-bin-dir /path/to/kairyu/bin --memory-budget 8G
```

Upstream BRAKER4 documentation is preserved in [UPSTREAM_BRAKER4_README.md](docs/UPSTREAM_BRAKER4_README.md).

## License

`KelpieGene` preserves upstream BRAKER4's `MIT` license verbatim in [LICENSE](LICENSE). See [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) for upstream attribution and external software boundaries.
