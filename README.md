# Voice Production Kit

**v3.1.0** is a Windows-first, resumable toolkit for Chinese voice production. It validates task input, coordinates generation, checks audio, and exports portable handoff assets for downstream video work.

The repository contains tools and documentation. Production media, API credentials, local task state, and delivery files stay in the user workspace.

## Pipeline

    台本理解  →  配音生成  →  音频检查  →  自动裁剪与输出
       │              │              │                │
    schema checks   resumable API   loudness,        ranked MP3,
    role matching   submit/poll     clipping, VAD    QC report, handoff

The pipeline is split into four stages:

1. **台本理解** validates the task JSON, dialogue whitelist, role references, and requested output.
2. **配音生成** submits and monitors jobs, saving progress so an interrupted run can resume.
3. **音频检查** measures loudness, clipping, voice activity, and duration, then ranks variants.
4. **自动裁剪与输出** trims extra speech when recognition can establish the target line, writes normalized MP3 when requested, and exports the selected tracks.

Project state uses atomic checkpoints and a durable submit-intent journal. A paid request is journaled before network submission; a missing response is marked for reconciliation before another submit is allowed. Multi-Chat work uses leases, stale-lock recovery, explicit failure escalation, and human approval gates bound to the reviewed input revision, artifact digest, and batch limit. Changes to those inputs invalidate the approval.

## Architecture

    User workspace
    ├── Project files and media
    ├── .codex checkpoints, leases, and submit journal
    └── Local voice dashboard
             │
             ├── Python pipeline ── Seedance API
             │        ├── Audio QC and trim
             │        └── voice-handoff.v1 bundle
             │                    └── video-production-kit
             └── Optional collaboration layer
                      ├── BaaS task metadata
                      └── 127.0.0.1 local agent

The portable media-production-voice-handoff.v1 contract is emitted as a voice-handoff.v1.json bundle. It carries relative asset paths, checksums, task identifiers, and QC-ranked tracks without embedding host-specific absolute paths. The receiving video-production-kit can validate and consume the bundle independently.

The optional BaaS layer coordinates task metadata. Its companion agent binds to loopback and uses an explicit CORS allowlist for local workspace operations. API credentials and production media remain in the local environment; neither is bundled in the repository.

## Quick start

Install and maintain the separate **media-production-env** first. Then install the voice toolkit from a trusted release:

    powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\package\install.ps1 -WorkspaceRoot D:\配音工作区 -ProjectName 项目名称

The resolver checks an existing media-production-env state, then a supported legacy state, or installs from an explicitly supplied package or the official release after SHA-256 verification. A bad explicit package stops the install. Legacy state and the old installer parameter aliases are supported for 90 days or until the next minor release, whichever comes first.

For an isolated repository install, omit the project name and add -UpdateOnly. This updates declared tools without creating a project. User Skills and project materials remain outside the update target.

## Offline synthetic demo

Run the deterministic self-test from the repository root:

    python -B package/skills/seedance-voice-video-batch/scripts/run_pipeline.py --project-root . --self-test

The self-test creates synthetic audio in a temporary directory and does not submit requests to a generation service. CI and unit-test results are synthetic engineering evidence; they do not represent a real production run or production volume.

Other release checks:

    python -B package/scripts/validate_package.py --package-root package --repo-root .
    python -B -m unittest tests/test_workflow_state.py tests/test_voice_pipeline.py tests/test_voice_handoff.py tests/test_voice_agent.py tests/test_v3_architecture.py tests/test_release.py -v
    node --check package/baas-app/app.js
    node --test tests/test_voice_baas.js

## Security and release

Release validation scans package files and active repository text, rejects leaked credentials, runtime caches, media, and databases, and checks the bundled dashboard exception. See [SECURITY.md](SECURITY.md) for the repository boundary and [CHANGELOG.md](CHANGELOG.md) for release history.

## Related material

- [Install and update guide](package/INSTALL.md)
- [Start here](package/START-HERE.md)
- [Test results](tests/TEST-RESULT.md)
- [Pipeline task format](package/skills/seedance-voice-video-batch/references/task-format.md)
- [Voice handoff contract](package/skills/seedance-voice-video-batch/contracts/README.md)
- [BaaS architecture](docs/BaaS应用架构-v3.md)
