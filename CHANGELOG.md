# Changelog

## v3.1.0 — 2026-12-14

- Split voice production into task validation, generation, audio QC, and trimming/output modules.
- Added durable submit-intent journaling, atomic workflow checkpoints, stale-lock recovery, lease reclamation, failure escalation, and input-bound human approval gates.
- Added the portable voice-handoff.v1 contract for QC-ranked audio delivery to video-production-kit.
- Hardened the local companion agent with loopback-only binding, explicit CORS rules, and cross-platform workspace operations.
- Aligned environment ownership and installer messaging on media-production-env; explicit package paths now fail closed.
- Added Windows install smoke and staged PyInstaller build verification without replacing the tracked dashboard executable.
- Added Ubuntu and Windows CI, full-repository leak validation, and release acceptance tests.
- Removed four unreferenced historical PDF manuals and refreshed install, security, and workflow documentation.
- Legacy environment state and installer parameter aliases remain supported for 90 days or until the next minor release, whichever comes first.

## v3.0

- Introduced the portable multi-project workspace and seven Codex skills.
- Added the local voice dashboard and optional BaaS collaboration layer.
- Separated environment management into the standalone media-production-env package.
- Restricted toolkit updates to declared tools and protected project materials, local credentials, task records, and user Skills.

## v2.2 — environment separation

- Moved Python, FFmpeg, API configuration, and model-routing ownership into the standalone media-production-env package.
- Kept the voice toolkit focused on voice workflows, project structure, and the dashboard.
- Required trusted package hashes and a clear stop when no supported environment source is available.
- Preserved a time-limited compatibility path for installations using the previous environment state root.

## v2.1

- Added multi-Chat handoff leases, wait-for-feedback behavior, and timed retries.
- Added a strict terminal-state gate before pullback and delivery.
- Added explicit model and reasoning-effort validation for Chat handoffs.
- Added full-access setup checks and made the record stage a one-way terminal step.

## v2.0

- Established the multi-project voice-production workspace.
- Added the initial voice-production skills, dashboard, quick guide, and detailed manual.
