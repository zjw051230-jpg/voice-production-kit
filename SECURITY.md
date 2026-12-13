# Security policy

## Data boundary

The repository contains source code, release documentation, and one declared Windows dashboard executable. Do not commit API credentials, access tokens, live provider databases, production audio or video, private task state, customer material, or delivery files.

The media-production-env package owns Python, FFmpeg, API configuration, and related local environment tools. The voice installer checks that environment and never copies its credentials or database into this repository or the project workspace.

The local companion agent is intended to bind only to 127.0.0.1 and applies an explicit CORS allowlist. The optional BaaS layer is for collaboration metadata; keep credentials and production media in their local owners.

## Release checks

Before accepting a release, run the repository validator with both roots:

    python -B package/scripts/validate_package.py --package-root package --repo-root .

The validator scans active repository text, including docs and tests; it rejects credential patterns, blocked internal-domain markers, cache artifacts, media, database files, and unapproved binaries. The packaged dashboard is the only binary exception.

The Windows smoke test uses temporary workspace, Codex home, environment state, and shortcut paths. Do not point it at a real user profile or production workspace.

## Reporting

Do not post credentials, private databases, or production media in issues, pull requests, chat, or logs. Report a suspected vulnerability with a concise description and reproduction steps, omitting secret values and user data.
