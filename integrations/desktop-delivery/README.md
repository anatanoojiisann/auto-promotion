# Local desktop delivery

This integration runs a reviewed batch of X replies, Facebook comments or Instagram comments through a compatible local Auto Promotion MCP service. It is separate from the web application and the phone worker. It installs no timer service and registers no startup tasks.

## Offline verification

Use a Python 3.12 virtual environment from this directory. The tests use temporary SQLite databases, a simulated service and synthetic account roles. They do not need a registered account or a running server.

```sh
python -m pip install -r requirements.txt
python -B operate.py test
python -B tests/verify_delivery_recovery.py
# With the full ../desktop-runtime/requirements.txt installed
python -B tests/verify_review_setup.py
```

The suite checks eight accounts with eight items each, late and early starts, both US daylight saving transitions, wakeups after a timing change, stale authorization, exclusive cutoffs and resource contention. The recovery drill uses separate child processes and interrupts them during preflight, an ambiguous submission, a completed submission and receipt verification. It requires one simulated submission per case, including after restart.

## Integration requirements

Use the [desktop installation and review guide](../desktop-runtime/README.md) for a fresh workspace. The desktop overlay and launcher are separate from the base server. The operator requires the following local state.

- An existing review ledger at `<data_root>/var/research/operations.sqlite3` with schema version 1, a selected plan, registered account roles and reviewed decisions. Use `review.py init` to create a new AuraX plan after local account enrollment. Only `review.py` handles intake and editorial decisions. Delivery commands never bootstrap an empty ledger.
- A trusted local `<service_root>/scripts/local_release_launcher.py` supporting the `mcp` command. The service must expose release and route checks, account state, the daily board, discussion bindings, platform-specific native evidence and the draft lifecycle. Submission requires `prepare_task` and `start_task` with the expected frozen manifest hash. A service that only accepts an unbound task ID is incompatible.
- A private JSON file **outside the checkout**. Set `AP_DESKTOP_DELIVERY_CONFIG` to its absolute path. Keep service credentials and browser data in the managed service. An example for one speaker follows.

```json
{
  "service_root": "/absolute/path/to/managed-service",
  "data_root": "/absolute/path/to/local-operator-data",
  "roles": {
    "fb_primary": "<registered account ID>"
  },
  "instances": {
    "fb_primary": "<registered local browser instance>"
  }
}
```

Use platform-appropriate absolute paths. Assign only the roles present in the authorized plan. Direct X readers use `x_reader_a` and `x_reader_b`. Other X speakers use `x_delegated`, `x_brand` or `x_secondary` and require both a registered reader and separate evidence of the speaker's own controls. The brand and secondary roles are AuraX-only. Facebook roles are `fb_primary` and `fb_secondary`, each with its own instance mapping. Instagram uses `ig_primary`. The service verifies identity and permission independently. Synthetic test identifiers cannot open the managed transport without a private configuration.

## Lifecycle

Use `python operate.py --help` for syntax. Each operation names a planning day with `--round YYYY-MM-DD`. Day boundaries group records from 23:00 Beijing time. Each live command requires explicit authorization for its scope and `--live`.

| Command | Effect |
| --- | --- |
| `prepare` | Inspect the approved queue and account gaps locally. |
| `queue-reviewed` | Stage eligible local rolling drafts. No starts. |
| `delivery-preview` | Read the exact task IDs from `--tasks` and return the ordered manifest, account timing and digest. |
| `delivery-start` | Recompute the same manifest and require the matching `--digest`. Only this command creates a new grant. |
| `delivery-status` | Inspect counts, effective timing, per-account progress and worker health. |
| `delivery-retime` | Update only the batch timing, using the current digest. The response contains the replacement digest. |
| `delivery-pause`, `delivery-resume` | Pause new handoffs or explicitly resume the same authorized scope. Require the current digest. |
| `delivery-stop` | Revoke further handoffs. A stopped batch cannot resume. |
| `receipt` | Read back the original service task with `--task`. |

Use identical task order and optional `--starts-at` and `--until` arguments on preview and start. Include an explicit UTC offset. The start is inclusive and the end exclusive. Missing the start does not require a previous receipt. The worker checks the persisted account interval and both US coasts before every handoff. If either New York or Los Angeles is between 01:00 inclusive and 09:00 exclusive, the worker waits. Changing a batch cutoff cannot extend a frozen service deadline or cancel a task already handed to the service.

DBOS stores one account workflow per batch execution under `<data_root>/rounds/<day>/workflows/`. Use one operator and a stable data root per ledger. A browser shared by several accounts is serialized. The ledger commits submission intent before calling the service. An interrupted workflow can repeat a check, but an existing intent only permits receipt reconciliation. Unknown or moderated submissions retain their original bindings. Only independently verified receipts count as confirmed. Legacy drafts remain reserved and cannot be started through this integration.

The `delivery-worker` command is internal. It requires a matching process registration, current token and running grant. Keep local ledgers, workflow databases, private configuration and command output outside source control.
