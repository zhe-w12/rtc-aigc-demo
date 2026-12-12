# Repository Guidelines

## Project Structure & Module Organization

This repository contains a CRA/CRACO React frontend and a Python FastAPI RTC backend. `web/` application code lives in `web/src/`, static assets in `web/public/`, and component styles beside components as `index.module.less`. `server-python/rtc_server/` owns RTC session and allowlisted VoiceChat API behavior. Add AIGC definitions under `server-python/scenes/<scene-id>.json`, using `default.json` as the schema example. `server/` preserves the upstream Koa source for reference and its original regression tests. Root scripts in `package.json` start the Python backend and web frontend; generated `build/`, `web/build/`, coverage, virtual environments, bytecode and log directories should not be committed.

## Build, Test, and Development Commands

- Install the backend with `python -m venv server-python/.venv` and `server-python/.venv/Scripts/pip install -e server-python` on Windows. Install web dependencies with `yarn install --frozen-lockfile` and `yarn --cwd web install --frozen-lockfile`.
- With RTC credentials configured in `.env.local`, `yarn dev` starts the Python server and web app together.
- `yarn --cwd web build` creates the production frontend bundle.
- `yarn --cwd web eslint`, `stylelint`, and `prettier` apply frontend checks and fixes; review their rewrites before committing.

## Coding Style & Naming Conventions

Frontend TypeScript is strict. Follow `web/.prettierrc`: two spaces, single quotes, semicolons, 100-column lines, and ES5 trailing commas. Use PascalCase for React component directories/types, camelCase for functions and variables, `use...` for hooks, and `UPPER_SNAKE_CASE` for constants. Keep `.tsx` and its `.module.less` file together. Python server code uses four-space indentation and type annotations at service boundaries. Keep scene keys and OpenAPI field casing unchanged.

## Testing Guidelines

The Python backend is the runtime service. Run `python -m compileall -q server-python/rtc_server` for syntax validation and verify session isolation, proxy validation, RTC signatures, and SSE behavior with local adapters before release. `yarn --cwd server test` runs the preserved upstream Koa reference suite; `yarn --cwd web test` runs Jest through CRACO. Name frontend tests `*.test.ts` and colocate them with the behavior they cover. No numeric coverage threshold is configured.

## Commit & Pull Request Guidelines

Recent history uses concise Conventional Commit prefixes such as `feat:`, `fix:`, `docs:`, and `chore:`. Prefer an imperative summary; add a scope when useful, for example `fix(server): reject partial credentials`. Pull requests should explain affected flows, list validation commands, call out environment or scene-schema changes, link the relevant issue, and include screenshots for visible UI changes.

## Security & Configuration

Copy `.env.example` and `web/.env.example` to ignored `.env.local` files. Never commit App Keys, AK/SK pairs, tokens, or third-party credentials; reference server secrets from scene JSON as `${ENV_NAME}`. Report vulnerabilities through `SECURITY.md`, not a public issue.
