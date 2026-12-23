# Contributing

Thank you for contributing to `agent-session-kit`.

## Ground rules

- Keep the core package **zero-dependency** (Python 3.10+ standard library only).
- Never commit real user transcripts, private keys, or API tokens. All tests must use synthetic fixtures.
- New agent adapters belong in `agent_session_kit/adapters.py` with an explicit `ASKIT_<AGENT>_DIR` environment override and unit tests in `tests/test_kit.py`.

## Running checks locally

```bash
python3 -W error -m unittest discover -s tests -v
bash -n install.sh
```

## Bug reports

When opening an issue, include your Python version, target CLI version, and a minimal synthetic JSONL snippet reproducing the issue. Do not attach raw session transcripts.
