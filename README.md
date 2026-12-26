mac-ci tests trusted GitHub pull requests on your Mac.

## Try it offline

Use Python 3.10 or later with Git. No Python packages, GitHub account, agent software or service setup are needed for this example. In the unpacked directory, run:

```sh
./mac-ci status --config example-config.yml --json
./mac-ci log --config example-config.yml --last 5
./mac-ci help exits
```

A fresh account gets `state: ok` with no messages. This means **no recorded problems**, not that GitHub access works. Status and log only read local records. Run `rules` to check GitHub. Every operational command requires `--config FILE`. Use `--json` before or after the command. The files with `.yml` names use JSON syntax (a subset of YAML). Unknown fields are errors.

## Trust boundary

Use a dedicated, non-admin Mac account named `underground`, never your own login. Execution and publishing refuse other accounts, including root. Give the account read-only access to the unpacked release and settings. Give it a private writable data folder. Run only one service for that folder. Never start a second publisher for the same status.

Only list authors you trust with **everything the account can access**. Same-repository code still runs as that user. The default branch selects the test command, but the PR controls the files the command runs. There is no sandbox. Anyone with the publishing token can lie about a result. Keep secrets out of commands, settings, test output and repository files.

## Enable a repository

1. Merge a `.mac-ci.yml` into the trusted default branch **before** requiring the check. Example:

   ```json
   {"command": ["python3", "tests/run.py"], "env": {"MODE": "mac"}}
   ```

   `command` is an argument list, not a shell string. `env` is optional. Write one JSON object to `$MAC_CI_RESULT` or print it as the last JSON line: `{"planned":3,"passed":3,"failed":0}`. Exit zero with all planned tests passed, at least one test and no failures. Missing counts are not a pass.
2. Copy `example-config.yml` outside the checkout. Set `repos` to a nonempty list of objects: `name` (`owner/repo`), `authors` (exact GitHub logins, including the `[bot]` suffix for apps) and `default_branch`. Set `github_token_cmd` to an argument list that returns a token. Use a GitHub identity with read access to contents, pull requests and branch policy, plus permission to write statuses and PR comments. Do not grant push rights.
3. From the dedicated account, use your actual repo and PR number in these commands:

   ```sh
   ./mac-ci gate example/widgets 12 --config settings.yml
   ./mac-ci run example/widgets 12 --config settings.yml
   ./mac-ci watch --once --config settings.yml
   ```

4. After a successful run, require `mac-local` on the default branch. Check with `./mac-ci rules --config settings.yml`. Start `./mac-ci watch --config settings.yml` in the foreground with your service manager. To roll back, stop the watcher before pointing it at a previous verified release. Restart after settings changes.

## Settings

| Optional key | Default | Meaning |
|---|---|---|
| `interval` | `60s` | Delay between polling rounds |
| `time_limit` | `10m` | Test deadline; durations use positive integers with `s`, `m` or `h` |
| `status_name` | `mac-local` | GitHub status context |
| `data_dir` | `~/.local/share/mac-ci` | Absolute or `~/` path for private state, work and logs |
| `log_days` | `30` | Days to retain log records |
| `alert` | disabled | Argument list for a command that reads one event on stdin |

## Blocks

| Command | Responsibility |
|---|---|
| `gate REPO PR` | Check an open, non-draft PR from the same repository against allowed authors. Return its exact head SHA. |
| `checkout REPO PR` | Gate, fetch and verify a clean checkout, then remove it. The Python `checkout` context yields the temporary folder during use. |
| `test REPO PR` | Gate and check out the head. Run the default branch recipe. Save a local receipt with counts and log path. |
| `report REPO PR` | Publish the matching local receipt only after checking the PR again. Only this block writes to GitHub. |
| `run REPO PR` | Run the full sequence. A closed PR or changed head gets no final result. Only the service can decide a documentation-only skip. |
| `rules` | Record branch requirements and push permissions. |
| `watch [--once]` | Recover interrupted work, poll one PR at a time across repositories, remember tested heads and refresh rules daily. |
| `status` | Show last results, queued PRs, rule age, token information and active messages. |
| `log [--last N] [--run ID] [--follow]` | Read `log.jsonl` in plain text or as JSON lines. |

All five PR commands accept `--sha SHA` to require a specific PR head. Use the full ID returned by `gate`: 40 hex characters for SHA-1 or 64 for SHA-256. A short ID or a commit that is no longer the PR head is refused. For SHA-256 repositories, use Git with `git init --object-format=sha256` support.

Use one data folder for manual runs and polling. Stop the watcher before a manual run. A malformed repository entry is isolated in watch mode if other entries are valid.

## Interfaces

Format 1 allows new fields. A rename or removal requires a new format number. See [exit codes](spec/exit-codes.json) or `mac-ci help exits`. Status exits 0 for `ok`, 1 for `attention`, 78 for settings errors. Refusals use 2, bad syntax 64, network errors 69, internal errors 70, contention 75, unsafe operations 77 and timeouts 124. Interrupt and stop use 130 and 143.

* `status --json`: `format`, `program`, `state`, `facts` (objects with `name`, `text`) and `messages` (objects with `id`, `text`, `do`, `since`).
* Alert input: one message plus `format`, `program` and `event` (`begin` or `end`). Failed deliveries stay queued for retry. Make the receiver idempotent in case delivery succeeds just before a crash.
* `log --json`: one object per line with `format`, `time`, `level` (`info`, `warning`, `error`), `run`, `block`, `text`.

An optional omp extension lives in `omp/`. Put `mac-ci` on PATH, load the extension and pass `--mac-ci-settings /path/to/settings.yml` to omp. It asks only for `status --json` at startup, with a two-second deadline. Other clients can read the same output without loading the extension.

## Source checks and release

Run these commands in a clean source tree. Linux CI checks the Python runner, example, privacy rules and archive. Run the optional adapter test separately with Bun. The runner does not use Bun.

```sh
python3 scripts/run_tests.py
bun test tests/notice.test.ts
python3 scripts/build_release.py --output-dir dist
(cd dist && shasum -a 256 -c mac-ci.tar.gz.sha256)
```

Use `git -c core.hooksPath=.githooks push` to scan each outgoing commit for private addresses and home paths. The same built-in checks run in CI without secrets.

Publish the archive and checksum together. Pin an exact version, archive URL and SHA-256 in the deployment manifest. Verify the digest against that pin before unpacking into a new read-only directory. The executable is `mac-ci` at the archive root. Check `mac-ci help exits` before switching versions.
