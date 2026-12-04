# Changelog

## v0.3.0

- Process audio in parallel while Anki stays available for review. Choose Auto or 1–10 concurrent files.
- Track progress in a minimizable window with cancellation and a results summary. Save processing records in batches and flush completed work on finish or cancellation.
- Configure multiple target audio fields per deck, with an optional same-note reference and a fixed LUFS fallback.
- Sample clips from a chosen deck and field, compare original and processed playback, and see the measured LUFS for both. Adjust True Peak, LRA, and dual mono in Preview or Advanced settings.
- View and restore original backups by scope. Restored files are locked against automatic processing and can still be normalized manually. The legacy backup directory stays available for its associated profile.
- Apply settings without closing the window, save and close, or save and confirm a batch for existing audio.
- Enable dual mono by default, detect FFmpeg in common macOS locations, and carry over existing deck rules and backups on upgrade.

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
