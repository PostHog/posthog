# ty type checking

ty runs alongside mypy.
mypy is the authoritative type checker, and ty is a fast second pass.

## Where ty runs

- CI: the `code-quality` job in `ci-python.yml` runs `ty check` on the whole repo. A ty error fails the job.
- Pre-commit: lint-staged runs `ty check` on staged Python files.

Feedback on ty is welcome in #team-devex.

## Manual usage

```bash
uv run ty check path/to/file.py    # Check specific files
uv run ty check posthog ee         # Check directories
```

## ty and mypy

- mypy runs with the django-stubs plugin and is the source of truth.
- ty does not read mypy's coded `# type: ignore[code]` comments.
  When both checkers need a suppression, add `# ty: ignore[<rule>]` after the mypy one.
- `unused-ignore-comment` is an error, so a `ty: ignore` that ty no longer needs fails the check.

## Configuration

ty's built-in Django support reads `django-types`, and PostHog uses `django-stubs`.
Rules that misfire on idiomatic Django and DRF code are off under `[tool.ty.rules]` in `pyproject.toml`.
Suppress a single false positive with `# ty: ignore[<rule>]` on that line.
Turn a rule off only when it misfires across the codebase.
