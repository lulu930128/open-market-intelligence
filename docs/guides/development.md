# Development guide

This page contains the engineering details intentionally kept out of the public README.

## Local setup

Complete the source installation in the [getting-started guide](getting-started.md) first.

## Run the backend directly

From the repository root:

~~~powershell
$env:PYTHONPATH = (Resolve-Path backend).Path
.\.venv\Scripts\python.exe -m uvicorn app.main:app --reload --host 127.0.0.1 --port 8400 --app-dir backend
~~~

## Run the frontend directly

~~~powershell
Set-Location frontend
npm run dev
~~~

Preferred local endpoints are:

- dashboard: <code>http://127.0.0.1:3000</code>
- API documentation: <code>http://127.0.0.1:8400/docs</code>
- health: <code>http://127.0.0.1:8400/api/system/health</code>
- readiness: <code>http://127.0.0.1:8400/api/system/readyz</code>
- AI tool schema: <code>http://127.0.0.1:8400/api/ai/tools</code>

When using the production launcher, inspect its selected ports instead of assuming these preferred values.

## Safe validation

The repository includes a validation wrapper with timeouts, centralized logs, and sensitive-port warnings:

~~~powershell
.\scripts\run-safe-validation.ps1 -Profile quick
.\scripts\run-safe-validation.ps1 -Profile backend
.\scripts\run-safe-validation.ps1 -Profile frontend
.\scripts\run-safe-validation.ps1 -Profile full
~~~

Every profile checks test output locations. The quick, backend, and full profiles check both the backend and Execution Runtime architecture rules. Pytest is opt-in. Use explicit files or node IDs for affected backend tests, and add architecture pytest when the affected boundary calls for it. An explicit `backend/tests` target runs the full backend suite, including architecture tests.

~~~powershell
.\scripts\run-safe-validation.ps1 -Profile backend -BackendPytestArgs @("backend/tests/test_crypto_market.py")
.\scripts\run-safe-validation.ps1 -Profile quick -IncludeArchitectureTests
.\scripts\run-safe-validation.ps1 -Profile backend -BackendPytestArgs backend/tests
~~~

Choose the smallest profile that covers the changed area. The default profiles do not start a long-running runtime, run Playwright, or clear a port owner. On frontend and full profiles, `-IncludeE2E` runs the Order Desk with its own offline Python fixture and private build, followed by the general browser suite. `-SkipBuild` omits the desk suite and uses an isolated development server for browser smoke tests. Safe validation turns off live browser flags and server reuse, and directs API requests to a disconnected local port during both build and startup. Use the dedicated Playwright configs for narrower validation or a separately authorized live check.

### Isolated test runs

On the registered Windows workspace, the two PowerShell runners open a fresh run through `ProjectTestTemp.ps1` unless the caller already holds one. For a standalone test or a group of related commands, run the following from the checkout root. Keep all child processes inside the block so the retention lock remains held.

~~~powershell
& C:/work/engineering/_shared/project-test-temp/ProjectTestTemp.ps1 -ProjectRoot $PWD.Path -Test {
    .\.venv\Scripts\python.exe -B scripts/check-test-output.py
    if ($LASTEXITCODE) { throw 'Validation output policy failed' }
    .\scripts\run-backend-tests.ps1 -PytestArgs @('-q', 'backend/tests/architecture/test_validation_outputs.py')
}
~~~

On an independent checkout, the runner needs an existing local `temp/run-<32 hex digits>` directory with no links or junctions. Set `PROJECT_TEST_TEMP`, `TEMP`, `TMP` and `TMPDIR` to its absolute path for the duration of the run. The ephemeral Windows CI jobs use [initialize-ci-run.ps1](../../scripts/validation/initialize-ci-run.ps1). They capture backend receipts under `ci-results/` and browser reports under `playwright/<suite>/` within that directory.

Use [the Python workspace helpers](../../scripts/validation/workspace.py) for explicit output paths. The pytest plugin rejects existing base directories and removes only numbered pytest aliases after the session. Test data and failures remain available until retention applies. The local cleaner keeps active runs, reparse points and items modified or created in the last 14 days. Preserve selected evidence separately before that window expires. See [project ownership and retention](../architecture/ProjectOrganization.md) and the [frontend validation commands](../../frontend/README.md#驗證).

## README screenshots

With the regular OMI runtime running, capture the maintained 2560 × 1440 README images with:

~~~powershell
node scripts\capture-readme-screenshots.mjs
~~~

The script navigates the local interface and opens the dock. It does not submit an OMI question, call an LLM, or write market data.

## Repository map

~~~text
Open Market Intelligence/
├─ backend/
│  ├─ app/
│  │  ├─ ai/                 decision core, evidence, tools, and contract
│  │  ├─ market_data/        provider-neutral canonical data and resolution
│  │  ├─ market/             Taiwan market capabilities
│  │  ├─ us_market/          US market and research capabilities
│  │  ├─ jp_market/          Japan market context
│  │  ├─ kr_market/          Korea market context
│  │  ├─ crypto_market/      crypto providers and runtime
│  │  ├─ resource_market/    commodity reference data
│  │  ├─ jobs/               scheduled and bounded background work
│  │  └─ routers/            FastAPI outward routes
│  ├─ alembic/               database migrations
│  └─ tests/                 backend regression tests
├─ frontend/
│  ├─ src/app/               Next.js App Router
│  ├─ src/components/        dashboard, details, charts, and OMI dock
│  ├─ src/lib/               API and projection helpers
│  └─ e2e/                   Playwright smoke tests
├─ agents/omi_mcp_server/    thin repository MCP adapter
├─ execution/                shared order contracts and validation
├─ execution_runtime/        execution service, journal and bounded diagnostics
├─ execution_manual_mock/    isolated local order fixtures
├─ execution_kgi_simulator/  simulator qualification and source checks
├─ docs/
│  ├─ architecture/          durable architecture contracts
│  ├─ product/               product direction and quality bar
│  ├─ guides/                user and developer guides
│  └─ assets/readme/         maintained screenshots
├─ scripts/                  launcher, validation, and maintenance tools
│  ├─ diagnostics/           bounded observers and offline analysis tools
│  └─ validation/            per-run workspace and pytest helpers
├─ Installer/                Windows package builder
├─ data/                     local runtime data, ignored by Git
├─ temp/                     per-run test outputs, ignored by Git
└─ reports/                  generated reports, ignored by Git
~~~

## Engineering references

These documents describe current implementation and contribution contracts. They are not required for ordinary use.

- [Architecture index](../architecture/index.md)
- [Current implementation state](../architecture/CurrentImplementationState.md)
- [Backend architecture](../architecture/BackendArchitecture.md)
- [OMI decision contract](../architecture/OmiDecisionContract.md)
- [External interfaces](../ExternalInterfaces.md)
- [Product vision](../product/ProductVision.md)
- [Operating model](../product/OperatingModel.md)
- [Quality bar](../product/QualityBar.md)
- [Roadmap](../product/Roadmap.md)
- [Contributing](../../CONTRIBUTING.md)

## Local-only engineering material

Codex configuration, agent instructions, individual agent runs, and one-off execution plans are local workflow material. They are ignored by Git and should not be added to releases or public documentation.

Use a task directory under the project root's `temp/` for all temporary test data, caches, and disposable test output. The workspace cleanup policy applies to this directory. Keep migrations, backups, acceptance evidence, and recovery files in the owner's existing location under `data/`. PostgreSQL maintenance uses `data/pg-maintenance-<publication>/`. Restrict access before writing protected material. Keep local settings, credentials, data copies, and large artifacts out of Git and release packages.

For other engineering output, use another disk when space, performance, or data volume warrants it. Record the task, owner, purpose, absolute path, and cleanup point in the existing execution plan. At closeout, check live dependencies, return the evidence and recovery resources to the project, and update operational references. Verify hashes, access controls, and consumer reads before removing the temporary workspace. Preserve original paths in historical receipts.

Keep permanent external storage outside temporary cleanup. Its owner maintains the configured path and documents the location, purpose, and recovery procedure in the existing operations guide.
