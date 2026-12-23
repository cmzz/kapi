# Contributing to Kapi

Thanks for your interest! Kapi is a harness for coding agents, so its own changes follow the same discipline it enforces: specified behaviour, independent verification, and tests.

## Getting started

```bash
git clone https://github.com/cmzz/kapi.git
cd kapi
uv sync --locked
uv run pytest -q
```

Requirements: Python 3.11+, Git, [uv](https://docs.astral.sh/uv/). The [OpenSpec CLI](https://github.com/Fission-AI/OpenSpec) is needed when you add or validate specs.

## How to propose a change

1. **Open an issue first** for anything beyond a small fix, describing the problem and the behaviour you expect.
2. **Behaviour changes go through OpenSpec.** Add a change under `openspec/changes/<change-id>/` with `proposal.md`, `tasks.md` and spec deltas, then run:
   ```bash
   openspec validate <change-id> --type change --strict
   uv run python3 scripts/check_spec.py --change <change-id>
   ```
3. **Ship tests with code.** Every behaviour change in `src/kapi/` needs matching tests in `tests/`. Tests must isolate state with `tmp_path` and fake external processes; never depend on real credentials, `~/task_log` or a real goal store.
4. **Keep the invariants.** Do not weaken anything in [docs/principles.md](docs/principles.md) — in particular, a worker must never verify its own output, and unknown cost must never be treated as free.

## Pull request checklist

- [ ] `uv run pytest -q` passes
- [ ] `bash scripts/check-doc-refs.sh` passes
- [ ] OpenSpec change validates (for behaviour changes)
- [ ] Docs updated (`docs/`, `INSTALL.md`, plugin docs) if user-facing behaviour changed
- [ ] No secrets, personal paths or private data in code, tests or docs

## Reporting security issues

Please do not open public issues for vulnerabilities. See [SECURITY.md](SECURITY.md).

## License

By contributing you agree that your contributions are licensed under the [MIT License](LICENSE).
