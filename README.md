# SentenceAudio Loudness Normalizer

An Anki add-on that normalizes sentence audio in selected decks, using a fixed loudness target or matching word audio on the same note.

It was made for workflows where sentence audio is mined from video with tools such as asbplayer, while other audio on the same card may come from a different source and therefore have a noticeably different loudness.

## Features

- Configure multiple decks in one settings window.
- Choose the sentence audio field and an optional word audio reference field for each deck.
- Include subdecks per deck. A separately configured subdeck uses its own settings.
- Normalize audio with FFmpeg and check the loudness after encoding.
- Configure the fixed LUFS target, True Peak, and LRA.
- Automatically process newly added or updated audio.
- Re-process existing audio after changing loudness settings.
- Back up the original audio before the first normalization.
- Re-process from the original backup instead of repeatedly transcoding an already-normalized MP3.
- Keep the processed audio under the original Anki media filename, so card templates do not need to change.

## Initial settings

```text
Decks:         Not configured
Fixed LUFS:    Not configured
True Peak:     -1.5 dBTP
LRA:           7.0 LU
Auto process:  enabled
Backups:       enabled
```

Set at least one deck, its sentence audio field, and a fixed LUFS target to start processing.

## Requirements

- Anki Desktop
- FFmpeg available in `PATH`, or an explicit path to `ffmpeg.exe` configured in the add-on

## Installation

Download the `.ankiaddon` file, install it through **Tools → Add-ons → Install from file**, and restart Anki. An upgrade carries over the previous deck settings and original-audio backups. [Latest GitHub Release](https://github.com/zcd-3/anki-sentenceaudio-loudness-normalizer/releases/latest)

## Usage

After installation:

**Tools → SentenceAudio 响度 → 设置…**

Add a row for each deck and select its sentence audio field. To match word audio on the same note, also select the word reference field. The fixed LUFS setting applies when the reference is blank or cannot be measured. For a first test, try a fixed target of −18 LUFS and the default True Peak ceiling of −1.5 dBTP.

Use **保存并重新处理现有音频** in settings to apply changes to existing audio. The batch report lists files whose measured loudness differs from the target by more than 1 LU.

You can also configure LRA, automatic processing, backup behavior, and the FFmpeg path.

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

1. Match the card's deck to its settings and read filenames from the sentence audio field.
2. Measure the word audio when available and use it to set the target loudness.
3. Back up the original media file the first time it is processed when backups are enabled.
4. Normalize with FFmpeg and measure the encoded result. Apply additional peak-limited gain when it brings the result closer to the target.
5. Replace the media file in `collection.media` with the normalized version, using the same filename.
6. Record the settings and measured loudness. When backups are enabled, later processing uses the original backup.

## Development

The add-on entry point and settings live in `__init__.py`. FFmpeg analysis and normalization live in `audio.py`.

The repository intentionally excludes generated `.ankiaddon` packages and local audio/state data. Release builds should be attached to GitHub Releases.

## AI assistance

This project was developed with AI assistance.

## License

MIT
