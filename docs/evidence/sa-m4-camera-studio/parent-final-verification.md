# Parent final verification supplement

- Commit under test: `998765a` plus refreshed evidence only.
- Local worktree virtualenv was rebuilt offline so `tests/test_m4_examples.py` could invoke the repository-local interpreter required by its documented commands.
- Initial local-venv run: 2 failed / 512 passed because editable `.pth` was hidden; an explicit site-packages `openjutsu` link corrected imports without changing source.
- Final full suite: **514 passed in 520.22s**, 0 failed, 0 skipped.
- Focused browser test: **1 passed in 20.21s**.
- Transient prior browser test rerun: **1 passed in 32.49s**.
- `pvg verify` selected production/test files: **3 files, 0 issues**.
- `pvg gates --changed ee280c3`: **PASS, 8 warnings, 0 skipped**.
- Earlier full-suite infrastructure failures and the clean final result are retained in adjacent logs.
