# Changelog

## v0.2.0

- Configure multiple decks with separate sentence audio fields and subdeck settings.
- Match sentence loudness to word audio on the same note, with a fixed LUFS fallback.
- Measure the encoded output and apply peak-limited gain when needed.
- Report files whose measured loudness differs from the target by more than 1 LU.
- Carry over the previous single-deck configuration on upgrade.

## v0.1.0

Initial public release.

- Graphical settings window.
- Deck and field selection.
- Configurable LUFS / True Peak / LRA.
- FFmpeg path selection.
- Automatic processing for newly added or updated notes.
- Manual re-processing of existing audio.
- Original-audio backup and processing-state tracking.
- Deck, audio field, and target LUFS are intentionally unset by default.
