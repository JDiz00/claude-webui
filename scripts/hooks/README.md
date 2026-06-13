# Git hooks

Project-managed git hooks. Enable them once per clone:

```sh
git config core.hooksPath scripts/hooks
```

## pre-commit

Runs `scripts/i18n_parity.py` when `static/i18n.js` is staged. It blocks the
commit if any of the 12 locales in the `LOCALES` object is missing a key that
`en` defines, or has duplicate keys — the recurring cause of red
`test_<lang>_locale.py` CI runs.

The guard parses `i18n.js` with a comment/string-aware walk (validated against
Node's `Object.keys`), so unlike the per-language tests it has no blind spots
and covers every locale. Clear a reported gap automatically with
`python3 scripts/i18n_parity.py --fix` (de-dups + adds missing keys as English
fallbacks — the UI falls back to English anyway), then translate at leisure.
Bypass once with `git commit --no-verify`. CI enforces the same invariant via
`tests/test_i18n_parity.py`.
