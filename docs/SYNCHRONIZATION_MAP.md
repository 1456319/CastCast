<!-- WARNING: Editing this file or ignoring its contents during feature development may cause catastrophic app desynchronization between the Android App, embedded Android daemon, and Chromecast components. -->

# CastCast Synchronization Map & Checklist

This document is the authoritative inventory of architectural components, their roles, and their boundaries. It replaces the old scenario-based narrative with stable section IDs, inventories, and contract definitions.

## Feature Placement Algorithm

When adding a new feature or file, determine its placement using the following algorithm:

1. **Does it provide HTTP endpoints or SSE events?** -> `api-contract`
2. **Is it a core daemon service/orchestrator?** -> `core-service`
3. **Does it handle media streaming or proxying?** -> `media-routing`
4. **Is it a standalone utility/middleware (e.g., metadata extraction)?** -> `utility-middleware`
5. **Is it a web client adapter or UI component?** -> `web-client`
6. **Does it bridge Android native code and web?** -> `android-bridge`
7. **Is it related to the Chromecast receiver/sender?** -> `cast-sender-receiver`
8. **Does it handle configuration or persistent state?** -> `config-state`
9. **Is it a build script, daemon bootstrap, or release artifact?** -> `operations-release`

## Stable Section IDs & Inventories

*   **`core-service`**: Core daemon logic and orchestration. (e.g., `daemon/castcast/service.py`)
*   **`api-contract`**: HTTP routes, SSE events, and frontend wrappers. (e.g., `daemon/castcast/api.py`, `src/app/lib/daemon.ts`)
*   **`media-routing`**: Proxying, DRM, and media delivery. (e.g., `daemon/castcast/mediaserver.py`)
*   **`utility-middleware`**: Standalone utilities and metadata extraction. (e.g., `daemon/castcast/metadata.py`)
*   **`web-client`**: Frontend application and React components. (e.g., `src/app/App.tsx`)
*   **`android-bridge`**: Capacitor plugins and Android native code. (e.g., `RootProvisionPlugin.java`)
*   **`cast-sender-receiver`**: Chromecast receiver HTML/JS and sender logic. (e.g., `daemon/castcast/receiver/index.html`)
*   **`config-state`**: Configuration files and persistent state storage.
*   **`operations-release`**: Build scripts, daemon bootstrap, and release artifacts. (e.g., `bundle-android-ffmpeg.sh`)

## Contract Tables

### HTTP Routes
| Method | Path | Request Schema | Response Schema | Error Codes | Daemon Owner | Frontend Wrapper | Test |
|---|---|---|---|---|---|---|---|
| GET | `/status` | — | `languages: {audio, subtitles, choices}` | 500 | `service.py` | `daemon.status` | `test_playback_languages.py` |
| POST | `/languages` | `{audio, subtitles}` from the choices in status | Saved pair and choices | 400 invalid, 500 write failure | `api.py` and `service.py` | `daemon.setLanguages` | `test_playback_languages.py` |
| POST | `/cast` | Optional local `audio_index` and `subtitle_index` from preflight | Casting result or error for unavailable selections | See response error | `service.py` | `daemon.cast` | `test_playback_languages.py` |
| POST | `/new_queue/add` | ... | ... | ... | `api.py` | `daemon.ts` | ... |
| GET | `/diagnostics/logs` | ... | ... | ... | `api.py` | `App.tsx` | ... |

### SSE Events
| Name | Producer | Payload Schema | Frontend Subscriber/State Owner | Ordering/Replay Behavior | Test |
|---|---|---|---|---|---|
| `new_queue` | `service.py` | `{"items": [...]}` | `daemon.ts` | ... | ... |
| `status` | `supervisor.py` | `{...}` | `App.tsx` | Single source of truth | ... |

### Config/Env Keys
| Default | Owner | Type | Secret Classification | Validation | Health/UI Display | Migration |
|---|---|---|---|---|---|---|
| ... | ... | ... | ... | ... | ... | ... |

### Persistent State
| Path | Schema/Version | Writer | Readers | Migration/Rollback | Test |
|---|---|---|---|---|---|
| `languages.json` under the daemon config directory | `{audio, subtitles}` using canonical three-letter codes | `CastService.set_languages` | `CastService` at startup | Missing or invalid files fall back to supported `default_language`, then English. Older builds ignore this file. | `test_playback_languages.py` |
| `~/.config/castcast/new_queue.json` | JSON | `service.py` | `service.py` | ... | ... |

### Native Plugins
| TypeScript Signature | Java Method/Event | Registration | Permissions | Lifecycle Behavior | Test |
|---|---|---|---|---|---|
| `RootProvision` | `startDaemon` | Capacitor | ... | ... | ... |

### Receiver Contract
| Sender Producer | Receiver Consumer | Payload Shape/Defaults | Compatibility Policy | Test |
|---|---|---|---|---|
| `supervisor.py` | Shaka demo receiver `07AEE832` | `media.customData.asset.extraConfig.preferredAudioLanguage` and `preferredTextLanguage` default to `en-US` | Preserve the asset configuration and playback parameters on retry. Only text track IDs go into `activeTrackIds` for language selection. | `test_playback_languages.py` |
| `service.py` | `mediaserver.py` | Prime `/proxy/` URLs carry `audio` alongside the encoded source URL | Each DASH period retains the requested audio language, then English or the first labelled option. Keep unknown groups, video and text. | `test_playback_languages.py` |

#### Playback language changes

The web client reads supported codes from status. Saving defaults writes the pair atomically without issuing a receiver command. Each new Prime load and local queue snapshots the defaults. Existing sessions keep their resolved URLs. Local stream numbers are valid only for the original input. Match audio by ordinal after preparation and map embedded subtitles to served WebVTT IDs.

When changing these contracts, check `languages.py`, `service.py`, `mediaserver.py`, `supervisor.py`, `api.py`, `daemon.ts`, `PlaybackLanguageSettings.tsx` and the local selectors in `App.tsx`. The Android package embeds the same daemon. Run the synchronization check, daemon tests, frontend tests and web build. Verify actual TV behavior separately using the device checklist in `daemon/README.md`.

### Build Artifacts
| Source | Output | Generation Command | Whether Committed | Freshness Check |
|---|---|---|---|---|
| `daemon/` | `dist/daemon/` | `npm run build` | No | CI check |
