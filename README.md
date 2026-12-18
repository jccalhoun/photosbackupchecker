# Photos Backup Checker

A Windows tool that finds the files Google Photos can't back up, shows why, and makes lossless copies of the ones that only have a format problem, such as TIFF scans.

It can then move the originals out of your photos folder, so Google Photos stops trying to back them up. Nothing is moved until you confirm, and moves can be undone.

> **Status:** tested on Linux with a set of deliberately awkward sample files. On Windows it has scanned a large photo library and converted a first few files, but hasn't had wider testing. Start with a few files, and keep a separate backup of your originals.

## Features

- **Explains every problem.** Files are grouped by reason: unsupported format, too small, too large, damaged, misnamed and so on.
- **Converts without losing quality.** 8-bit images become lossless WebP, and 16-bit images become 16-bit PNG.
- **Checks its work.** Each copy is read back from disk and compared with the decoded original, pixel by pixel.
- **Keeps the details.** Date taken, camera, GPS, colour profile and rotation carry over.
- **Moves originals out of the way.** Subfolders are preserved, and **Put originals back...** undoes it.
- **Leaves other programs' files alone.** Lightroom, Luminar, LRTimelapse and iCloud Photos files are listed but never converted or moved.
- **Leaves OneDrive online-only files alone.** It flags them without downloading them.

## Requirements

- Windows
- [Python](https://www.python.org/downloads/) 3.10 or later
- `pillow`, `numpy`, `tifffile` and `imagecodecs`, which the launcher installs on first run

## Getting started

1. Download or clone this project, and keep the `.py` and `.bat` files together.
2. Double-click `Start Photos Backup Checker.bat`.

Or run it from a terminal:

```
py -m pip install pillow numpy tifffile imagecodecs
py photos_backup_checker.py
```

## Usage

1. Choose the folder that Google Photos backs up, then press **Scan**. Scanning only reads files.
2. Click a reason on the left to see its files. **Save report (CSV)...** exports the full list. Right-click a file to show it in its folder, open it or copy its path. After converting, the menu can also show the converted copy or the moved original.
3. Select about five files, including a 16-bit one, and press **Convert selected**.
4. Check that the copies reach Google Photos with the right dates.
5. Press **Convert all**.

You can stop at any time. Scan again to carry on where you left off.

In Google Photos, set the backup quality to **Original quality**. Storage saver compresses photos, which undoes the point of lossless copies.

### Options

| Option | Default | What it does |
| --- | --- | --- |
| 16-bit photos become | 16-bit PNG | PNG keeps every bit but is large. 8-bit WebP is smaller but not fully lossless. |
| Use the file's modified date | On | Fills in the date taken when a photo has none. If only part of a date is recorded, such as the year, the tool keeps that part and fills in the rest. |
| Skip files with a same-named JPG, PNG or HEIC | Off | Useful if you already exported a copy. Skipped files aren't moved. |
| Save copies in a separate folder | Off | Otherwise copies go beside the originals. Google Photos needs to be backing up the folder you choose. |
| Move the originals out of the photos folder | On | Moves them to `<photos folder> - originals`, or a folder you pick outside the photos folder. |
| Also move files that can't be converted | On | Puts them in a `_Could not convert` subfolder. |

## What it looks for

The rules come from [Google's help page](https://support.google.com/photos/answer/6193313), as of December 2026. They're constants near the top of `photos_backup_checker.py`, so they're easy to update.

| Can't be backed up | Might not be backed up |
| --- | --- |
| Photo or video format not on Google's list | RAW files from cameras not in the tool's short `RAW_LISTED` set, because support depends on the model |
| 256 x 256 pixels or smaller | Only one side is 256 pixels or less |
| Photo over 200 MB or 200 megapixels | Contents don't match the extension, such as a JPEG named `.png` |
| Video over 10 GB | JPEG or MPEG with an unlisted extension, such as `.jfif` or `.mpeg` |
| Empty, damaged or unreadable | OneDrive online-only files, which aren't opened |

Files that belong to another program are listed under **Other programs' files (left alone)**. That covers Lightroom and Luminar catalogs and previews, folders named `cache`, folders starting with a dot, and `iCloud Photos`. If they're a big share of the total, close that program and move its whole catalog folder out of the photos folder.

Files that aren't photos or videos are listed separately. Be careful about moving `.xmp` files: they can hold your Lightroom edits and need to stay beside their photos.

## What it can fix

| File | Result |
| --- | --- |
| TIFF, BMP, TGA, PCX, PPM, JPEG 2000 | Lossless WebP, or PNG for 16-bit images and any the WebP format can't hold |
| PNG over 200 MB | Lossless WebP, reduced to 8-bit if needed |
| PSD | Flattened WebP copy |
| Misnamed image, `.jfif`, `.mpeg` and similar | Exact copy with the right extension |

Multi-page TIFFs become one file per page, and embedded preview images are left out.

Some copies can't be exact. The **Result** column says so when:

- a 16-bit image was reduced to 8-bit
- a CMYK or LAB image was converted to RGB
- an extra channel, such as a scanner's infrared channel, was left out
- a PSD was flattened
- partly transparent pixels had to be recalculated
- two decoders disagreed about a compressed TIFF, which can mean damage

**Not converted:** RAW files, unsupported videos, JPEG XL (`.jxl`), PSB, 32-bit or floating-point TIFFs, and images over 200 megapixels.

## Moving and restoring files

- An original is moved only after its copy has been saved and checked.
- A photo's `.xmp` and `.pp3` edit files move with it, unless another photo might need them.
- Moves never overwrite a file. Between drives, the moved file is compared with the original before the original is removed.
- If a problem may be temporary, such as a full disk or a file in use, the original stays where it is.
- **Move selected without converting...** moves files you pick, such as RAW or too-small photos, into subfolders named by reason. Google Photos won't have these files.
- **Put originals back...** returns everything moved out of the current photos folder. It can also delete the converted copies, but only those this tool made that haven't changed since.

Undoing a move doesn't remove anything already uploaded to Google Photos.

**Before moving originals, check for:**

- **Lightroom:** moved photos that are in a catalog show as missing until you point Lightroom at the new folder.
- **Folder syncing, such as FreeFileSync:** the next sync may delete the moved originals from the other side.

The tool warns you if it sees a Lightroom catalog or a FreeFileSync database.

> **Back up the originals folder separately.** Google Photos will only have the converted copies.

## Where it keeps its records

Everything is in `%LOCALAPPDATA%\PhotosBackupChecker`:

| File | Contents |
| --- | --- |
| `converted.csv` | Each converted file, its copies, and whether they're exact |
| `moves.csv` | Every move, written before the file is moved |
| `created.csv` | Size and SHA-256 hash of each copy, so undo deletes only unchanged ones |
| `settings.json` | Your last folder and options |
| `put back problems.txt` | Anything the last undo couldn't restore or delete |

**Don't delete `moves.csv` while originals are moved out.** Undo depends on it.

## Known limits

- Google doesn't say exactly how it counts files it can't back up, so the totals may not match.
- Scanning reads only image headers, so a photo that's damaged further in can still look fine. Converting reads the whole image and catches more.
- The camera model can't be read from some RAW files, such as Canon `.cr3`.
- The list shows up to 20,000 files at once. The CSV report and **Convert all** include every file.
- To limit memory use, the tool converts as many files at a time as half your processor's cores, up to four. Images over 40 megapixels go one at a time. Thousands of large scans can take hours.

## Project files

```
photos_backup_checker.py            The tool
Start Photos Backup Checker.bat     Installs the libraries on first run, then starts the tool
README.md                           This file
```

## Disclaimer

This project isn't affiliated with Google.
