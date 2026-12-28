# SmartLex

<!-- video -->

https://github.com/user-attachments/assets/2f66ee2a-84ef-4162-ab95-8493c5e7e0b9

<!-- /video -->

>### **Find any file by the words inside it.**
> SmartLex searches inside your documents, photos, recordings and videos. It works offline, and your files never leave your computer.


## Install

You need Python 3.10 to 3.14 and [pipx](https://pipx.pypa.io).

```bash
pipx install "smartlex-search[audio]"
smartlex
```

Leave out `[audio]` if you don't need to search recordings and videos by what is said in them.

You can search right away. File names come first, then what's inside your files, then text in photos and scanned PDFs, then spoken words. New, edited and moved files are picked up while the app is open.

**Spoken words** are off at first. Turn on "Search spoken words" in Settings, and SmartLex downloads a speech model once (up to 900 MB for the default one). It understands Hindi, English and 24 other European languages. Recordings with subtitles or lyrics, inside them or in a file next to them, are searched by those instead. Playing from the exact second needs VLC or mpv.

## Search tips

| Type | To find |
|---|---|
| `invoice 2024` | Files with these words, best matches first |
| `"project deadline"` | The exact phrase |
| `report -draft` | Files with "report" but not "draft" |
| `type:image receipt` | Only images; also `doc`, `sheet`, `slide`, `audio`, `video`, `code` |
| `budget ext:xlsx` | Only one file type |
| `notes path:projects` | Only files in a matching folder |

Small typos are fine: `recieve` still finds "receive".

Press `Enter` to open a result, `Ctrl+Enter` to show it in its folder and `Esc` to clear the search. To search from a terminal, run `smartlex-cli --dir ~/Documents --query "tax 2024"`.

## Supported files

| Kind | Formats |
|---|---|
| Documents | `pdf` `docx` `odt` `epub` `txt` `md` |
| Sheets and slides | `xlsx` `ods` `csv` `pptx` `odp` |
| Images | `png` `jpg` `jpeg` `webp` `bmp` `tiff` `tif` `gif` |
| Audio | `mp3` `wav` `flac` `m4a` `ogg` `aac` `opus` |
| Video | `mp4` `mkv` `mov` `webm` `avi` `m4v` |
| Subtitles | `srt` `vtt` `lrc` |
| Code and data | `py` `js` `ts` `c` `cpp` `h` `hpp` `html` `htm` `xml` `json` `yaml` `yml` |

## Update or remove

```bash
pipx upgrade smartlex-search
pipx uninstall smartlex-search
```

Before uninstalling, open Settings and press "Remove…" next to "Remove SmartLex data" to delete the index and your settings. Your own files are never touched.

## Speed

Measured on a laptop with an Intel Core i5-1235U and 16 GB of RAM, with 49,072 real files (690 MB).

| | |
|---|---|
| First indexing | 35 seconds |
| Search | 8 ms typical (median), 77 ms or less for 95% of searches |
| Search with text previews | 42 ms typical, 132 ms or less for 95% of searches |
| Disk space used | 467 MB |

Reading text in a photo takes about 1.6 seconds, and an hour of speech about six minutes. Each file is read once, in the background.

## License

Copyright (c) 2025 Daksh Goel.

SmartLex is free software: you can use, change and share it under the terms of the GNU General Public License, version 3 or any later version. It comes with no warranty. See [LICENSE](https://github.com/dakshgoel2008/SmartLex/blob/main/LICENSE).
