# Third-Party Notices for KelpieGene 0.1.0rc1

`KelpieGene` is Kairyu Bio's ARM64/Apple Silicon and RAM-aware downstream flavor of `BRAKER4`.

## Upstream Work Included Under MIT License

- **BRAKER4** (`https://github.com/Gaius-Augustus/BRAKER4`)
  - Pinned commit: `04eeedbdabe3148504f02dfe1fc8bd97ae6286f5` (`main`, latest tag `v0.8.1-beta`)
  - Authors: Henning Krall, Katharina J. Hoff
  - License: `MIT` (`Copyright (c) 2025 Katharina Hoff`, full text preserved verbatim in `LICENSE`)

## Strictly External Software (Not Included, Not Bundled)

- **GeneMark** (`GeneMark-ES`, `GeneMark-ET`, `GeneMark-EP+`, `GeneMark-ETP`, `gmes_petap.pl`, `gmetp.pl`, `gmhmme3`, `~/.gm_key`)
  - Copyright Georgia Institute of Technology (Mark Borodovsky, Alexandre Lomsadze, Tomas Bruna)
  - License: Academic-only, non-commercial, no-redistribution license.
  - **Boundary**: No GeneMark source code, executable binary, container image, or license key is included, copied, downloaded, or redistributed in `KelpieGene`. Users must obtain their own licensed installation directly from Georgia Tech and configure `GENEMARK_PATH` and `~/.gm_key`.

## External Workflow and Bioinformatics Subprocess Dependencies

`KelpieGene` invokes workflow tools as external subprocesses on `PATH` (preferring Kairyu Bio native ARM64 builds when installed, falling back to upstream binaries):

- **Snakemake** (`MIT`) and **pandas** (`BSD-3-Clause`) for workflow DAG scheduling
- **AUGUSTUS** / **BriardGene** (`Artistic-1.0` / `Artistic-2.0`)
- **miniprot** / **VizslaProt** (`MIT`)
- **gffread** / **SpitzGFF** (`MIT`)
- **samtools** / **CollieBAM** (`MIT`)
- **bedtools** / **SheltieBed** (`MIT`)
- **RepeatMasker** / **PumiMask** (`OSL-2.1`) and **RepeatModeler** / **MudiRepeat** (`OSL-2.1`)
- **TRF** / **TollerTR** (`AGPL-3.0`)
- **minimap2** / **WhippetMap** (`MIT`)
- **RMBlast** (`Public Domain`)
- Optional external tools invoked by BRAKER4 rules (`TSEBRA`, `HISAT2`, `DIAMOND`, `StringTie`, `compleasm`, `BUSCO`, `OMArk`, `tRNAscan-SE`, `Infernal`, `FEELnc`, `pybarrnap`, `AGAT`, `FANTASIA-Lite`) retain their respective upstream licenses and are not bundled.
