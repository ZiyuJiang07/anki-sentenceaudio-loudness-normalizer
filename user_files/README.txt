This directory stores persistent add-on user data.
Anki preserves existing contents of user_files across add-on upgrades.

The add-on stores:
- profiles/<profile_key>/original_sentence_audio/: original audio backups
- profiles/<profile_key>/normalized_state.json: per-file normalization records
- profiles/<profile_key>/restore_locks/: locks preventing automatic re-normalization of restored files
