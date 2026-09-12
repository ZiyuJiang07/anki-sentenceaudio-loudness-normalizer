# SentenceAudio Loudness Normalizer

An Anki add-on that normalizes audio referenced by a chosen note field (default: `SentenceAudio`) inside a chosen deck.

It was made for a workflow where sentence audio is mined from video with tools such as asbplayer, while word audio may come from a different source and therefore have a noticeably different loudness.

## Features

- Choose a target deck from a graphical settings window.
- Choose the audio field to process (default: `SentenceAudio`).
- Normalize audio with FFmpeg `loudnorm`.
- Configurable target LUFS, True Peak, and LRA.
- Optionally include subdecks.
- Automatically process newly added or updated audio.
- Re-process existing audio after changing loudness settings.
- Back up the original audio before the first normalization.
- Re-process from the original backup instead of repeatedly transcoding an already-normalized MP3.
- Keep the processed audio under the original Anki media filename, so card templates do not need to change.

## Default settings

```text
Deck:          KenJapaneseMining
Field:         SentenceAudio
Target:        -32.0 LUFS
True Peak:     -1.5 dBTP
LRA:           7.0 LU
Auto process:  enabled
Backups:       enabled
```

The `-32.0 LUFS` default reflects the original workflow this add-on was written for. You should adjust it to your own listening preference and audio sources.

## Requirements

- Anki Desktop
- FFmpeg available in `PATH`, or an explicit path to `ffmpeg.exe` configured in the add-on

## Installation

Download the latest `.ankiaddon` file from **GitHub Releases**, then open it with Anki and restart Anki.

## Usage

After installation:

**Tools → SentenceAudio Loudness → Settings…**

You can change the deck, field, target LUFS, True Peak, LRA, automatic processing, backup behavior, and FFmpeg path.

To apply a changed target loudness to cards that already exist, use:

**Save and re-process existing audio**

or:

**Tools → SentenceAudio Loudness → Re-process existing audio in target deck**

## Where files are stored

### Processed audio

Processed audio remains in Anki's normal `collection.media` directory and keeps the original filename.

### Original backups

Original audio is stored in the add-on's:

```text
user_files/original_sentence_audio/
```

The add-on also stores processing state in:

```text
user_files/normalized_state.json
```

`user_files` is intended to survive add-on upgrades.

## How it works

For each matching note:

1. Read filenames from the configured audio field.
2. Check that the note belongs to the configured deck.
3. Back up the original media file the first time it is processed.
4. Run a two-pass FFmpeg `loudnorm` analysis/normalization.
5. Replace the media file in `collection.media` with the normalized version, using the same filename.
6. Record the parameters used for that file.
7. If settings later change, regenerate from the original backup.

## Development

The add-on entry point and most application logic currently live in `__init__.py`.

The repository intentionally excludes generated `.ankiaddon` packages and local audio/state data. Release builds should be attached to GitHub Releases.

## AI assistance

This project was developed with AI assistance.

## License

MIT
