## Summary of Changes

<!-- What does this PR do? Describe the changes at a high level. -->

## Type of Change

- [ ] Bug fix (non-breaking change that fixes an issue)
- [ ] New feature (non-breaking change that adds functionality)
- [ ] Refactor (no functional change, improves code quality)
- [ ] Documentation update
- [ ] Breaking change (fix or feature that would cause existing behavior to change)

## Testing Checklist

- [ ] I have run the full unit test suite: `uv run pytest --timeout=30 -q --ignore=tests/test_integration.py`
- [ ] All existing tests pass
- [ ] I have added tests for any new code paths
- [ ] Code passes `uv run ruff check .`
- [ ] After an API change: `uv run python scripts/generate_openapi.py` was run and its files are committed

## Does This Break Anything?

<!-- Does this PR change any public APIs, CLI flags, config file format, or behavior that users depend on? If so, describe what changes and how users should migrate. -->

## Related Issues

<!-- Link any related issues: "Closes #123" or "Related to #456" -->
