<div align="center">

# PowerSystem · Renewable Energy Smart O&M Platform

> **Local development entry**: please read the [home-dev guide](stages/02-backend/deploy/home-dev/README.md) first and choose either the remote API or local backend workflow; the legacy local Docker preflight scripts no longer apply.

An integrated operations platform for renewable-energy assets — monitoring, alarm interpretation and guarded automation.

<p><i>Synthetic-data demo · production actions gated by permissions · traceable release evidence</i></p>

[中文](README.md) | English | [Documentation guide](notes/00-项目笔记总入口.md)

![Platform](https://img.shields.io/badge/platform-Windows%20%7C%20Linux-495057?style=flat-square)
![Stack](https://img.shields.io/badge/stack-Vue%203%20%C2%B7%20Go%20%C2%B7%20Python-1c7ed6?style=flat-square)
![Devices](https://img.shields.io/badge/fleet-143%20devices-2f9e44?style=flat-square)
[![Release](https://img.shields.io/github/v/release/Cyan-carp/PowerSystem?style=flat-square&color=e8590c)](https://github.com/Cyan-carp/PowerSystem/releases)
[![notes-check](https://img.shields.io/github/actions/workflow/status/Cyan-carp/PowerSystem/notes-check.yml?style=flat-square&label=notes-check)](https://github.com/Cyan-carp/PowerSystem/actions/workflows/notes-check.yml)

</div>

## Overview

**PowerSystem** is an integrated operations platform for renewable-energy assets — telemetry ingestion, time-series storage, alarm management, health scoring, failure prediction, LLM-assisted interpretation, and guarded automation.

The platform connects photovoltaic inverter telemetry to a time-series database, evaluates alarms, computes health scores and failure predictions, and uses large language models to explain alarm causes. Actions that modify the platform require explicit human approval before execution.

It runs in a browser and is also available as a Windows desktop client and an Android client. The desktop client reuses the same site and account system while adding tray support, system notifications and native file saving; the Android client is a WebView shell backed by the same web interface.

The platform is organized around one continuous loop — **ingest → store → detect → explain → act → review** — rather than a set of disconnected scripts. Each stage has its own source directory and acceptance milestones; the notes Vault and source code are physically separated, and releases, rollbacks and recovery are traceable.

> **Current status**: the production pointer, stage state, runtime switches and known limitations are maintained only in the [current system status](notes/00-当前系统状态.md).

> **Data notice**: all plants, devices, alarms and metrics in this repository are synthetic demo data and must not be used as a basis for real plant operations.

## Key capabilities

- **Data pipeline and capacity visibility** — Simulators publish telemetry every 5 seconds over MQTT QoS 1 to EMQX; a Go gateway validates and writes it to TDengine, with automatic replay after reconnects. The overview pushes status, power curves and station comparisons for 143 devices over WebSocket in near real time, while reports aggregate availability, timeliness and energy by station or device and export CSV. The demo console shows business-disk usage, and the operations dashboard provides multi-transaction lock monitoring and alerts; cleanup status is tracked on the [current system status](notes/00-当前系统状态.md) page.
- **Alarms, health and failure prediction** — Threshold and natural-language rules handle alarm detection, deduplication, recovery tracking and on-call filtering; failed AI interpretation keeps the underlying alarm facts intact. Operators can append on-site notes to devices and alarms. Health scoring combines availability, alarm density and telemetry quality, explicitly marking insufficient data as "Unknown". XGBoost predicts failure probability and risk level over the next 60 minutes, with a precursor ramp starting one hour before a predicted failure.
- **Model quality, registry and channels** — A quality view presents evaluation metrics, confusion matrices, calibration curves, drift events and the model version registry, with manual review feedback tracked separately. Models can be retrained, registered as candidates, trialed, promoted or rolled back from the UI; inference uses hot reload so model swaps do not interrupt service, and AI only explains drift or compares versions without triggering changes. The model channel panel shows configured model providers and, where supported, account balance.
- **AI assistant and page guide** — Ask about device status, alarms and reports in natural language, with citations from the platform knowledge base, inspection sheets, log attachments and optional web search results. Answers separate direct conclusions, verified facts and unverified explanations; a side-by-side assistant and page excerpt view are also available. A context-aware page guide explains each screen and can prefill questions for the assistant without sending them automatically.
- **Guarded operations and permissions** — Scheduled jobs such as daily reports and inspections support dry runs and delivery targets. Operations that write to the platform require independent security review and explicit human approval; production switches and actually enabled actions are governed by the [current system status](notes/00-当前系统状态.md) page. Administrators can register accounts in the UI and assign administrator or regular operator roles.
- **Multi-client access and traceable releases** — A Windows desktop client reuses the same online site and adds tray controls, system notifications, native "Save As" and connection recovery; the mobile browser layout and Android WebView client reuse the same web UI. Releases are documented per batch with source, images, checks actually performed, acceptance basis and rollback/forward-fix material.

## Architecture

```text
Site devices / simulators
      │  MQTT QoS 1
      ▼
    EMQX
      │
      ▼
  Go gateway / backend
      ├──► TDengine      time-series store (telemetry and history)
      ├──► PostgreSQL    business data, alarms, scheduled jobs
      ├──► Redis         latest-value cache
      └──► WebSocket ──► Vue 3 console (browser / desktop / mobile)
                             └──► AI agents (Q&A / operations / security review)
```

| Layer | Stack |
| --- | --- |
| Frontend | Vue 3 · Vite · TypeScript · custom UI and chart components |
| Desktop | Electron · TypeScript · NSIS (Windows x64 installer) |
| Mobile | Android · WebView shell reusing the web UI, with no native business code |
| Backend | Go 1.24 · Gin · GORM · WebSocket |
| AI & agents | Python 3.12 · LLM APIs · RAG · FastAPI model service |
| Data & messaging | TDengine · PostgreSQL · Redis · EMQX |
| Operations | Docker Compose · Nginx · Prometheus + Alertmanager · FRP · Feishu bot |

## Quick start

### Use the platform

Open the [hosted platform](https://www.cyancarp.cn/) and sign in with an existing account. Windows users can install `PowerSystem-Desktop-0.2.0-x64-Setup.exe` from the team delivery package; desktop installation does not require local backend services or developer tools. Android users can build and install the APK following the [stage twelve guide](stages/12-android-client/README.md) and confirm the server address on first launch.

The team desktop package is distributed separately from Git; installation, upgrade and rollback steps are included in `TEAM-GUIDE.md`. See the [user manual](notes/03-平台使用运维与二次开发手册/平台使用手册.md) for client usage.

### Local prerequisites

| Dependency | Version |
| --- | --- |
| Windows PowerShell | 5.1 or 7 (development scripts are written in PowerShell) |
| Docker | Local mode requires Docker Desktop; home-dev mode requires Docker CLI, SSH and a remote engine |
| Go | 1.24+ |
| Python | 3.12 |
| Node.js | 20.19+ or 22.12+ |

### Local development

```powershell
# 1. Clone the repository
git clone https://github.com/Cyan-carp/PowerSystem.git
cd PowerSystem
# 2. Prepare API and middleware connections per the home-dev guide, then start the frontend
cd stages\04-frontend
npm ci
npm run dev                       # http://127.0.0.1:5173
```

Backend environment, configuration templates, tunnels and `/api` and `/ws` proxy setup are documented in the [home-dev guide](stages/02-backend/deploy/home-dev/README.md) and [frontend development notes](stages/04-frontend/README.md); a standalone local Docker environment follows the corresponding stage manual.

### Common commands

Run these commands from the repository root.

| Purpose | Command |
| --- | --- |
| Frontend type check | `npm --prefix stages/04-frontend run typecheck` |
| Frontend unit tests | `npm --prefix stages/04-frontend test` |
| Frontend production build | `npm --prefix stages/04-frontend run build` |
| Development environment connection and stop | See `stages/02-backend/deploy/home-dev/README.md` |
| Note governance check | `python tools\note-governance\check_notes.py` |

## Common questions

- **The page loads but every API call returns 404** — check the active API address and Vite proxy target in the home-dev guide.
- **`npm run dev` rejects the Node.js version** — Vite requires Node.js 20.19+ or 22.12+; 18.x and 22.11 do not qualify.
- **Local development scripts fail under a path containing Chinese characters** — some Python virtual environments cannot be created under non-ASCII paths; use an ASCII path or a prepared interpreter as described in the stage manual.
- **Does a device showing "Offline" or "Unknown health" mean a device failure?** — No. Offline is based on the last report time; Unknown health means insufficient samples or abnormal telemetry. Neither alone equals a device fault.
- **Signed in after refresh, signed out when closing the tab** — JWTs are stored in `sessionStorage` and intentionally expire with the tab to avoid leftover sessions on shared machines.
- **The desktop app keeps running after closing the window** — the close button hides it to the tray; choose **Quit** from the tray menu for a full exit.
- **Desktop system notifications do not arrive** — check client notification settings, Windows Focus Assist and network state; notification delivery is best effort, and alarm records remain authoritative.
- **Can `docker compose down -v` clean the environment?** — Not recommended: `-v` removes database volumes. See the home-dev guide for stopping development services.
- **Report dates look inconsistent** — reports aggregate by Beijing calendar day and `end_date` is exclusive; align time zones before comparing.
- **A report does not refresh after switching pages and returning** — expected: results stay cached for the page session and only **Query / Refresh** loads new data; F5 or reopening the tab resets the window and results.
- **A port is reported as occupied but `netstat` does not show it** — on Windows, Hyper-V or WSL may reserve dynamic port ranges; check with `netsh interface ipv4 show excludedportrange protocol=tcp`.
- **Android client cannot connect or shows a blank page** — verify the phone network and the site address in Server Settings; the client only hosts the web page and does not work offline. Long-press the desktop icon to reopen Server Settings.

## Documentation

- **Manual & development** — [User manual](notes/03-平台使用运维与二次开发手册/平台使用手册.md) · [Operations and extension handbook](notes/03-平台使用运维与二次开发手册/平台运维与二次开发手册.md) · [Project directory guide](notes/00-项目目录导航.md)
- **Design & topics** — [Project overall design](notes/01-项目调研规划与开发建设记录/项目总体设计/00-索引·项目总体设计.md) · [Cross-version fixes and optimizations](notes/01-项目调研规划与开发建设记录/跨版本专项修复与优化/00-索引·跨版本专项修复与优化.md) · [Telemetry reliability fixes](notes/01-项目调研规划与开发建设记录/跨版本专项修复与优化/专项修复-遥测链路可靠性/00-索引·遥测链路可靠性修复.md)
- **Status & governance** — [Current system status](notes/00-当前系统状态.md) · [Engineering standards](notes/02-工程规范边界与验收治理/项目工程规范/00-索引·项目工程规范.md) · [Runtime artifacts index](notes/02-工程规范边界与验收治理/运行产物说明/00-索引·运行产物说明.md) · [Acceptance checklist](notes/02-工程规范边界与验收治理/项目验收与收尾清单/00-索引·项目验收与收尾清单.md)
- **Source code** — [Data chain](stages/01-data-chain/README.md) · [Backend](stages/02-backend/README.md) · [AI prediction](stages/03-ai-prediction/README.md) · [Frontend](stages/04-frontend/README.md) · [Feishu notifications](stages/05-feishu-notification/README.md) · [Security & recovery](stages/06-security-recovery/README.md) · [Alarm agent](stages/07-agent/README.md) · [RAG agent](stages/08-agent-rag/README.md) · [Operations agent](stages/09-ops-agent/README.md) · [Security agent](stages/10-security-agent/README.md) · [Windows desktop](stages/11-desktop-client/README.md) · [Android client](stages/12-android-client/README.md)
- **Deployment & agents** — [Deployment guide](stages/04-frontend/deploy/README.md) · [Upload and staged release rules](notes/02-工程规范边界与验收治理/项目工程规范/04-生产发布与恢复/01-上传服务器与分级发布规范.md) · [AGENTS.md](AGENTS.md) · [Agent governance](agents/README.md)

## Data and usage boundaries

Public repository content includes source code, configuration templates and notes. Models and test evidence under `artifacts/`, private `.env` files, data volumes and signing keys are not distributed with Git; a first deployment must generate models and prepare private configuration. All numbers in the demo environment and this document come from synthetic data.

Deterministic historical synthetic data in the demo environment may be cleared within an authorized task when preserving it materially blocks development or repair, without requiring a separate backup; scheduled cleanup, capacity monitoring and full-disk prevention remain product requirements and must be verified. See the [data and server policy](notes/02-工程规范边界与验收治理/项目工程规范/05-安全与能力边界/01-能力数据与服务器边界.md) for scope and safeguards; runtime start/stop and acceptance status are tracked only on the [current system status](notes/00-当前系统状态.md) page.

The Windows team package and Android APK are built as internal self-signed packages and distributed separately from Git; the Windows package requires the online platform, has no automatic updates and notification delivery is best effort. Release and rollback records for the telemetry reliability work are documented in the [telemetry reliability release gate](notes/04-系统部署发布备份与变更记录/部署与运维日志/05-发布工具链与文档治理/01-发布机制与门禁/53-遥测可靠性修复发布与前滚门禁.md); current runtime facts remain on the [current system status](notes/00-当前系统状态.md) page.

For development-agent onboarding, start with [AGENTS.md](AGENTS.md) and follow the [governance guide](agents/README.md) for solo work, collaboration workflows, tools and handoff templates.

## Repository layout

```text
PowerSystem/
├── stages/         Stage source code and per-stage READMEs
│   ├── 01-data-chain/      Data chain (simulator → MQTT → gateway → TDengine)
│   ├── 02-backend/         Backend (API, alarms, WebSocket)
│   ├── 03-ai-prediction/   Failure prediction, training and quality evaluation
│   ├── 04-frontend/        Vue console, mobile layout and deployment scripts
│   ├── 05-feishu-notification/  Feishu notifications
│   ├── 06-security-recovery/    Public security and backup recovery
│   ├── 07-agent/           Alarm interpretation and Q&A
│   ├── 08-agent-rag/       Retrieval-augmented Q&A
│   ├── 09-ops-agent/       Operations actions agent
│   ├── 10-security-agent/  Security review and gates
│   ├── 11-desktop-client/  Windows desktop client
│   └── 12-android-client/  Android client (WebView shell)
├── notes/          Obsidian notes Vault (design, acceptance, release logs, manuals)
├── agents/         Development-agent workflows, tools and handoff templates
├── artifacts/      Stage snapshots and batch evidence (not in Git)
├── deploy/         Edge-server deployment configuration
├── tools/          Note governance and knowledge graph checks
├── memory/         Project memory and collaboration rules (not acceptance evidence)
└── backups/        Backup registry (archives not in Git)
```

## Table of contents

- [Overview](#overview)
- [Key capabilities](#key-capabilities)
- [Architecture](#architecture)
- [Quick start](#quick-start)
- [Common questions](#common-questions)
- [Documentation](#documentation)
- [Data and usage boundaries](#data-and-usage-boundaries)
- [Repository layout](#repository-layout)
