# Repository Guidelines

## Project Structure & Module Organization

HolyFW generates observable business and attack activity in an enterprise AD lab. `commander/` generates and dispatches office tasks, `soldier/` executes them and reports results, and `attacker/` schedules attack tasks independently. Shared utilities live in `common/`. `sysmon_collector/` exports Windows events, and `dataset_processor/` extracts task-associated traffic and logs.

`role_profiles/` contains deployable office skills and OpenCode templates. `holyfw_assets/` exposes bundled resources. Keep `domain_resource.md`, `task_generation_constraints.md`, and `commander/prompt_resources/` aligned with executable skills. Regression tests and fixtures live in `tests/`.

## Build, Test, and Development Commands

Use Python 3.10+ and run commands from the repository root.

- `python -m pip install -e .` installs dependencies and CLI entry points for development.
- `python -m pip wheel . --no-deps --wheel-dir dist` builds the distribution using Hatchling.
- `python -m unittest discover -s tests -p "test*.py"` runs the regression suite.
- `python -m unittest discover -s tests -p "test_soldier_runtime.py"` runs focused soldier checks.
- `soldier listen` starts an execution endpoint. Start soldiers before running `commander`.
- `python -m dataset_processor --help` lists offline extraction options.

Live execution requires configured lab hosts and OpenCode. Office browser automation also requires Node.js and Playwright.

## Coding Style & Naming Conventions

All framework content must be in English, including code identifiers, comments, documentation, prompts, skills, configuration text, test fixtures, logs, errors, and generated task content. Other languages are prohibited.

Follow existing Python style with four-space indentation, type hints, `snake_case` functions and modules, and `PascalCase` classes. Prefer shared helpers and focused changes. Use `BEIJING_TZ` for task timestamps and preserve timezone-aware comparisons with existing UTC records. No formatter or linter is currently configured.

## Testing Guidelines

Use standard-library `unittest`, `unittest.mock`, and temporary directories. Name files `test_*.py` and methods `test_*`. Cover changed behavior, especially dispatch rollback, deadline synchronization, report retries, and persisted task compatibility. Mock network and model requests. Separate live lab validation from automated tests. No numeric coverage threshold is configured.

## Commit & Pull Request Guidelines

Use concise English action-oriented commit subjects describing the affected behavior. Keep commits focused. PRs should explain the problem, resulting behavior, validation commands, and configuration or deployment impact. Link relevant issues and include sanitized execution evidence when behavior depends on live services.

## Configuration & Experiment Data

Keep API keys in the environment variable selected by `llm.json`. Restrict live attack runs to authorized lab targets. Keep captures, transcripts, generated task files, caches, and `temp_results/` out of commits. Compare framework success labels with transcript evidence when assessing business completion.

Remove temporary and intermediate files created during development, testing, or analysis before completing the task. Keep source files and regression tests that are part of the intended implementation.
