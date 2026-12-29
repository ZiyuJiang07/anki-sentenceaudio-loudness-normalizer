# Audio Loudness Normalizer Config

- `deck_rules`: Map of deck names to `{ "field_names": [...], "include_subdecks": false }`.
- `target_lufs`: Fixed target loudness in LUFS (between `-70.0` and `-5.0`, e.g. `-17.0`).
- `auto_process_new_audio`: Automatically normalize newly added or updated audio in configured decks.
- `backup_originals`: Back up each audio file to `user_files/profiles/<profile>/original_sentence_audio/` before its first normalization.
- `true_peak`, `target_lra`, `dual_mono`, `processing_workers`, `ffmpeg_path`, `delay_ms`: Managed automatically with optimal defaults (`-1.5 dBTP`, `7.0 LU`, `true`, `0` auto workers, `"ffmpeg"` auto-detect, `1000 ms`).
