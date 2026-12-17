# MdiskTools

Based on (with thanks to Benjamin Brunzel)
https://asciijungle.com/posts/2026-03-02-archive-photos-mdisk-bluray.html

MdiskTools is a Linux app for preparing optical-disc data, creating an ISO, optionally burning it, and verifying a written disc. It provides a command-line interface and a Tkinter GUI using the same workflow.

## Requirements

- Python 3.10 or later
- `dd` (GNU coreutils)
- `mkisofs` or `genisoimage`
- `par2` for recovery files (optional when using `--no-par2`)
- `cdrskin` (default) or `growisofs` to burn an image
- `dvd+rw-mediainfo` for optional ISO fit checks
- `udisksctl` to mount a disc automatically during verification (or mount it yourself and pass `--mount-point`)
- Tkinter for the GUI (often packaged separately as `python3-tk`)

Install the required Linux packages with your distribution's package manager. For example, on Debian/Ubuntu, the relevant packages are commonly named `genisoimage`, `par2`, `cdrskin`, `dvd+rw-tools`, and `python3-tk`.

The GUI checks for external applications at startup and warns if a feature's application is missing. Run `python3 mdisk.py check-deps` to see the same report in the terminal.

## GUI

Run:

```sh
python3 mdisk.py
```

In **Create disk**, the source-directory chooser starts in `/run/media`. The suggested ISO destination is the user's `~/Downloads` folder, and the volume label and ISO filename are based on the selected source folder name and current date. **Quick size estimate** includes the selected PAR2 recovery allowance, estimated manifest size, block padding, and approximate ISO filesystem overhead (64 KiB fixed plus 1 KiB per file or directory); actual ISO size may vary. Before creating an image, the app checks that the ISO destination is writable and that no matching PAR2 outputs already exist. Move or remove conflicting PAR2 files before retrying. It then creates `manifest.sha256` in the source directory and displays hashing progress, then (unless disabled) creates PAR2 recovery files for each non-empty directory directly inside `CONTENT/` under `redundancy/` (or directly inside the source if it has no `CONTENT/` directory). While PAR2 opens files, the GUI shows the current file count. The progress bar also shows ISO construction and disc-writing percentages, including the estimated finish time when available. **Cancel** stops the estimate or preparation stages; it is disabled once disc writing begins. Create workflows append a process log beside the selected ISO as `<ISO path>.log` unless a different path is selected.

Enable **Split oversized sources into multiple ISOs** to pack whole files across ISO volumes. By default, capacity is read from the loaded disc. If no disc is present, choose a **25 GB**, **50 GB**, or **100 GB** target capacity instead. Packing reserves 2% of the selected capacity as a safety margin for ISO filesystem overhead; generated images are checked against the full selected capacity. Select an optional **Split work folder** for temporary staging; by default it uses the source folder's parent. Files are packed largest-first to use each volume efficiently; an individual file that cannot fit is reported as an error. Use media with the same capacity for all volumes. The source is not modified: each ISO contains its own manifest (and PAR2 recovery files when enabled). Split images are named `<name>-001.iso`, `<name>-002.iso`, and so on. If files with those names already exist, new volumes continue from the next number rather than overwriting them. A hidden checkpoint beside the ISO tracks completed volumes; select **Resume an interrupted split ISO build** after a stop to continue with the same source and build settings. The app rejects a resume if source file identity, size, or modification time changed, or if a completed ISO's size or modification time differs from the checkpoint. An in-progress ISO is discarded and rebuilt. Split volumes are never automatically burned; if splitting is needed while **Burn ISO after creating it** is selected, the app reports that the split images must be created without burning.

Use **Save settings…** and **Restore settings…** to export or reload all GUI tab values. The saved settings profile includes commented, shell-quoted CLI examples for create, write, fit-check, and verify workflows. Choose an operation and use **Copy CLI command** to copy just that command.

ISO images use UDF large-file support so PAR2 files larger than 4 GiB can be included. Access those files through the UDF filesystem; the ISO9660 view may report a limited size.

Use **Check ISO fit** to compare a prepared ISO's size with the loaded media, or **Write ISO** to write it without recreating or modifying the source directory. The fit check uses the media's free blocks from `dvd+rw-mediainfo`. Optionally choose a media info log file to append the command output for troubleshooting.
Choose `cdrskin` (the default) or `growisofs` in the **Disc writer** menu for either burning workflow.

In **Verify disk**, the app reads the entire device using `dd`, then verifies the manifest. Read progress is shown in the progress bar and byte counts are kept out of the scrolling log; when device capacity is available, the bar shows a percentage, otherwise it shows bytes read with an animated bar. Leave the mount-point field blank to ask `udisksctl` to mount the disc; alternatively, mount it yourself and provide its mount point. The automatic mount is left mounted after verification.

## RDX archive tool

`rdxpar.py` copies a source tree to a mounted RDX disk without creating or writing an ISO. Run it with no arguments for the GUI:

```sh
python3 rdxpar.py
```

Or use the CLI:

```sh
python3 rdxpar.py --source ./Photos --destination /mnt/rdx
```

The tool creates a new `<source-name>_YYYY-MM-DD` folder on the destination, copies the source files and directory structure, then creates a fresh `manifest.sha256` and (unless `--no-par2` is used) PAR2 recovery files under `redundancy/`. Existing root-level `manifest.sha256` and `redundancy/` content in the source are not copied; the source itself is never changed. The destination must be an existing mounted, writable directory with enough free space. Existing archive folders are never overwritten, and cancelled or failed work is kept out of the final archive folder.

```sh
python3 rdxpar.py --source ./Photos --destination /mnt/rdx --no-par2
```

PAR2 recovery requires `par2` (`sudo apt install par2` on Debian/Ubuntu). On macOS, install it with Homebrew (`brew install par2`). Tkinter is needed for the GUI; with Homebrew Python, install the matching `python-tk@<version>` formula, such as `python-tk@3.14` for Python 3.14.

## Command line

Build an ISO without burning:

```sh
python3 mdisk.py create --source ./ --iso ../archive.iso --label PHOTOS_2026
```

If `--label` is omitted, the volume label defaults to the source folder name and current date.

Burn after building (writes to the selected device; use with care):

```sh
python3 mdisk.py create --source ./ --iso ../archive.iso --device /dev/sr0 --burn
```

Split an oversized source into multiple ISO images sized for the loaded disc. If no disc is present, set a target capacity with `--capacity-gb`:

```sh
python3 mdisk.py create --source ./ --iso ../archive.iso --device /dev/sr0 --split
```

Available sizes are 25, 50, and 100 GB:

```sh
python3 mdisk.py create --source ./ --iso ../archive.iso --split --capacity-gb 50
```

The target capacity is decimal GB (1 GB = 1,000,000,000 bytes). Split images are created but not burned. Each create run appends a log to `<ISO path>.log` by default; override it with `--log-file`.

If the process stops, rerun the same command with `--resume` to skip completed volumes and continue the interrupted one:

```sh
python3 mdisk.py create --source ./ --iso ../archive.iso --device /dev/sr0 --split --capacity-gb 50 --resume
```

Keep the source and build settings unchanged; you may choose a different `--work-dir` if the previous staging folder ran out of space. The resume checkpoint is stored beside the ISO as a hidden file and removed after successful completion. Use `--log-file /path/to/create.log` to choose another process-log location.

Choose a different temporary work folder with `--work-dir` (the folder must already exist and be writable):

```sh
python3 mdisk.py create --source ./ --iso ../archive.iso --device /dev/sr0 --split --work-dir /mnt/fast-temp
```

The resulting files use names such as `archive-001.iso` and `archive-002.iso`. Files remain intact, each image has its own checksum manifest, and each disc can be verified separately with `mdisk.py verify`. If a later volume fails to build, already completed ISO files are kept and only the in-progress image is removed.

The default disc writer is `cdrskin`. Select `growisofs` instead with `--writer`:

```sh
python3 mdisk.py create --source ./ --iso ../archive.iso --device /dev/sr0 --burn --writer growisofs
```

Write a prepared ISO (without rebuilding it):

```sh
python3 mdisk.py write --iso ../archive.iso --device /dev/sr0
```

Use `--writer growisofs` to select `growisofs` instead of the default `cdrskin`:

```sh
python3 mdisk.py write --iso ../archive.iso --device /dev/sr0 --writer growisofs
```

Check whether a prepared ISO fits the currently loaded media:

```sh
python3 mdisk.py check-fit --iso ../archive.iso --device /dev/sr0
```

Append the media information output to a logfile:

```sh
python3 mdisk.py check-fit --iso ../archive.iso --device /dev/sr0 --log-file media.txt
```

Skip PAR2 recovery data:

```sh
python3 mdisk.py create --source ./ --iso ../archive.iso --no-par2
```

Read and verify a disc, letting `udisksctl` mount it:

```sh
python3 mdisk.py verify --device /dev/sr0
```

Or verify a disc that is already mounted:

```sh
python3 mdisk.py verify --device /dev/sr0 --mount-point /mnt
```

The SHA-256 manifest covers regular files in the source tree, excluding the generated root-level `manifest.sha256` and `redundancy/` directory. Symbolic links are rejected so a manifest cannot accidentally hash files outside the selected source. The ISO output must be outside the source directory.
