# SentenceAudio Loudness Normalizer

An Anki add-on that normalizes audio in selected decks to the loudness of a reference field or a fixed LUFS fallback.

It was made for workflows where sentence audio is mined from video with tools such as asbplayer, while other audio on the same card may come from a different source and therefore have a noticeably different loudness.

## Features

- Configure multiple decks in one settings window.
- Choose one or more target audio fields for each deck.
- Optionally use reference audio from the same note to set the loudness target.
- Include subdecks per deck. A separately configured subdeck uses its own settings.
- Normalize audio with FFmpeg and check the loudness after encoding.
- Compare a randomly selected clip before and after normalization using the current settings.
- Configure the fixed LUFS target, True Peak, LRA, and dual-mono measurement.
- Automatically process newly added or updated audio.
- Process large jobs in parallel with a modeless progress window and cancellation.
- Re-process existing audio after changing loudness settings.
- Back up the original audio before the first normalization.
- Restore original audio for a selected scope and keep restored files out of automatic processing.
- Re-process from the original backup instead of repeatedly transcoding an already-normalized MP3.
- Keep the processed audio under the original Anki media filename, so card templates do not need to change.

## Initial settings

```text
Decks:         Not configured
Fixed LUFS:    Not configured
True Peak:     -1.5 dBTP
LRA:           7.0 LU
Dual Mono:     enabled
Auto process:  enabled
Backups:       enabled
```

Set at least one deck, its target audio fields, and a fixed LUFS target to start processing.

## Requirements

- Anki Desktop
- FFmpeg available in `PATH`, from Homebrew or MacPorts in a standard macOS location, or through a path set in **高级设置**

## Installation

Download the `.ankiaddon` file, install it through **Tools → Add-ons → Install from file**, and restart Anki. An upgrade carries over the previous deck settings and original-audio backups. [Latest GitHub Release](https://github.com/zcd-3/anki-sentenceaudio-loudness-normalizer/releases/latest)

## Usage

After installation:

**Tools → SentenceAudio 响度 → 设置…**

1. In **常规设置** (General), select each deck's target fields and optional reference field. Enter a fixed LUFS target for notes without a measurable reference, and choose whether to process new and updated audio automatically.
2. In **音频试听** (Preview), choose a deck, field, and sample count, then click **随机抽样**. Select a result to see its original LUFS and compare playback. Adjust the audio settings and play the processed version again to see the result. Preview copies use the original backup when available and are stored in a temporary directory.
3. In **高级设置** (Advanced), adjust True Peak, LRA, dual mono, the FFmpeg path, and the number of concurrent files. Choose Auto for up to four workers, or manually select 1–10. The loudness controls are synchronized with Preview.
4. In **备份设置** (Backups), view backup counts and size, toggle backup creation, or select a scope to restore originals. After confirmation, restored files are locked against automatic normalization. Manual batch processing can normalize a locked file while preserving its automatic lock.

Use **应用设置** to save and keep editing, or **保存设置** to save and close. Use **保存设置并处理现有音频** to save, close, and scan for existing audio. The separate **Tools → SentenceAudio 响度 → 批量处理现有音频…** command also starts a scan. Confirm the file count to process the audio. The batch report lists files whose measured loudness differs from the target by more than 1 LU.

The processing window shows checked, processed, skipped, and failed counts while Anki stays available for review. Minimize it or reopen it from **Tools → SentenceAudio 响度 → 查看处理进度**. Cancellation stops the remaining work and saves the completed results. Processing state is written in batches and on completion or cancellation.

On macOS, automatic FFmpeg detection checks `PATH`, `/opt/homebrew/bin`, `/usr/local/bin`, and `/opt/local/bin`.

## Where files are stored

### Processed audio

Processed audio remains in Anki's normal `collection.media` directory and keeps the original filename.

### Original backups

For the profile associated with the legacy backups, new originals continue to use `user_files/original_sentence_audio/`. This is also the backup directory used by the earlier add-on versions. Other profiles keep their originals in their own directory. Profile-specific backups created by earlier test builds remain available in the backup overview and restoration tools.

Profile-specific originals, processing state, and restore locks are stored by the current Anki media folder under:

```text
user_files/profiles/
```

`user_files` survives add-on upgrades. For one Anki profile, the add-on associates the legacy directory automatically. With multiple profiles, use **关联旧版备份** in the profile that owns those originals. When both directories contain a backup with the same filename, the original in the legacy directory takes precedence.

## How it works

For each matching note and its selected audio files:

1. Match the card's deck to its settings and read filenames from its target fields. Process each shared filename once per batch.
2. Back up the original media file the first time it is processed when backups are enabled.
3. Measure the same note's reference audio when configured, and use its loudness as the target. Files without a measurable reference use the fixed fallback. Normalize with FFmpeg and measure the encoded result.
4. Replace the media file in `collection.media` with the normalized version, using the same filename.
5. Record the settings and measured loudness. When backups are enabled, later processing uses the original backup.

## Development

The add-on entry point and settings live in `__init__.py`. FFmpeg analysis and normalization live in `audio.py`.

The repository intentionally excludes generated `.ankiaddon` packages and local audio/state data. Release builds should be attached to GitHub Releases.

## AI assistance

This project was developed with AI assistance.

## License

MIT
