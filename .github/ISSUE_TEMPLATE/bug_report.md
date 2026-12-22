---
name: Bug Report
about: Report a bug or unexpected behavior in Huginn
labels: bug
---

## Describe the Bug

A clear and concise description of what the bug is.

## Steps to Reproduce

1. The request or command, such as the `curl` line or `huginn scrape <url>`
2. The settings that differ from the default
3. What happened

## Expected Behavior

What you expected to happen.

## Actual Behavior

What happened. Include `error` and `error_code` from the answer, or the traceback.

## System Information

- **OS**: (e.g., Ubuntu 24.04)
- **Python version**: (e.g., 3.12.8)
- **Huginn version**: (run `huginn --version`)
- **Browser backend**: Playwright or StarSearch
- **LLM provider and model**: only for extraction and research

## Logs

Start the server with `huginn serve --log-level DEBUG` and paste the part that
matters. Take keys, tokens and private addresses out first.

<details>
<summary>Log output</summary>

```
paste log here
```

</details>

## Additional Context

Whether it happens every time, on which site, and anything else that helps.
