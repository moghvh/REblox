# Contributing to REblox

Thanks for helping. For anything larger than a fix, open an issue first, so nobody works in vain.

## Set up

```powershell
git clone https://github.com/moghvh/REblox.git
cd REblox
pip install -e ".[mcp,probe,test]"
python -m pytest -q
```

The tests need no Roblox client. Reading a live client needs Windows; most tests also run on Linux, where the Windows-only ones are skipped. Tests that need [lune](https://github.com/lune-org/lune) or [rojo](https://github.com/rojo-rbx/rojo) are skipped when those are not installed. GitHub runs all of them on Windows; the versions it uses are in `.github/workflows/test.yml`.

A change to the decompiler also has to pass `python tests/corpus/run.py`, which takes some minutes and needs lune 0.10.5: it fetches ten open-source libraries, decompiles them, and compares the result with `tests/corpus/baseline.json`. If a change in the result is meant, run it again with `--update` and commit the new baseline.

## Never commit or attach

- Captures, snapshots, dumps or traces.
- Scripts, art or other content recovered from a game, also not as a test fixture. Write a small made-up case that shows the same thing; `tests/synth/` builds made-up memory.
- Account names, user ids, or anything else that points to a person.

This holds for issues and pull requests too.

## What fits

- Reading the client's memory stays read-only: no injection, hooks, writes or drivers.
- No cheats, no getting around Roblox's anti-cheat, and no getting around a refusal by Roblox to serve something.
- No hardcoded memory offsets: derive them in each run, and refuse when the checks fail.
- A command says what it did not read or could not check. It never fills a gap with a guess.

## Pull requests

- One subject per pull request.
- A fix comes with a test that fails without it.
- When a command or its output changes, change `README.md` and `skills/reblox/SKILL.md` too.
- Numbers in the README are measured. If your change affects one, measure it again or say that you did not.

Contributions are under the [MIT license](LICENSE), like the rest. Everyone taking part follows the [code of conduct](CODE_OF_CONDUCT.md).
