# Audio Loudness Normalizer (Simplified Personal Fork)

A simplified, English-only fork of [zcd-3/anki-sentenceaudio-loudness-normalizer](https://github.com/zcd-3/anki-sentenceaudio-loudness-normalizer) that normalizes selected audio fields (such as both sentence and word audio) across your Anki decks to a single target loudness (LUFS).

## Key Differences from Upstream

- **100% English UI** across menus, settings, progress dialog, preview, backups, and error messages.
- **No Advanced Settings tab**: optimal loudness defaults (`True Peak = -1.5 dBTP`, `LRA = 7.0 LU`, `Dual Mono = True`, auto parallel workers, auto FFmpeg detection including macOS Homebrew) are applied automatically.
- **No Reference Audio Field**: all configured fields normalize directly to your fixed Target Loudness (LUFS).
- **Smart Deck-Aware Audio Field Picker**: clicking **Select audio fields…** inspects only the notes actually in that deck and displays fields containing `[sound:...]` audio with note counts and note types, plus a one-click **Select All Audio Fields** button.
- **Simplified Preview Tab**: compares original vs. normalized playback using your target loudness and optimal defaults, without redundant parameter knobs.
- **macOS Qt 6 Layout Fix**: prevents wrapped hint labels in `QFormLayout` from being vertically clipped.
- **Full State & Backup Compatibility**: keeps the exact same package ID (`sentenceaudio_loudness_normalizer`), profile backup paths (`user_files/profiles/<profile_key>/`), and `normalized_state.json` schema (`algorithm: 2`) so previously normalized cards are skipped automatically and never re-processed.
- **Automatic Cross-Machine Migration**: automatically relocates your existing profile state and backups when you move to a new computer, username, or OS (matching by saved profile name, or automatically for single-profile Anki setups).

## Usage

1. Open **Tools → Audio Loudness → Settings…**
2. Add a deck, click **Select audio fields…**, pick the audio fields detected in that deck, and set **Target Loudness (LUFS)** (e.g. `-17`).
3. Optionally test clips in the **Preview** tab.
4. Click **Save & Normalize Existing** (or **Save** to only process future cards).

## License

MIT
