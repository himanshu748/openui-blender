# OpenUI Blender Renderer

**Native streaming OpenUI Lang 1.0 renderer for Blender.**

Renderer-track submission for Burn The Chat: OpenUI programs stream token-by-token into real Blender `UILayout` widgets, and generated actions mutate a live 3D lighting studio.

![OpenUI Blender renderer](assets/openui-blender-panel.jpg)

## Demo

- **Video:** [`assets/openui-blender-demo.mp4`](assets/openui-blender-demo.mp4) — 82 seconds, including a real capped Monid/Tripo generation
- **Example program:** [`examples/lighting_director.oui`](examples/lighting_director.oui)
- **Rendered output:** [`assets/openui-studio-render.png`](assets/openui-studio-render.png)
- **Live Monid validation:** [`assets/monid-live-render.png`](assets/monid-live-render.png) — a standard textured Tripo H3.1 generation imported into the studio and charged **$0.20**

The demo shows progressive streaming, native cards/metrics/buttons/selects/tables/forms, state bindings, host events, dependent/interval query refresh, a mutation-backed scene snapshot, clipboard export, light/camera/material/geometry control, form validation, a custom Blender render action, and a Monid/Tripo pipeline that turns a text prompt into a textured GLB inside the live Blender scene.

## Conformance

Current local results:

| Suite | Result | Command |
|---|---:|---|
| OpenUI 1.0 language fixtures | **59/59 passing** | `python3 tools/conformance.py` |
| OpenUI 1.0 interaction fixtures | **12/12 passing** | `python3 tools/interaction_conformance.py` |
| Runtime lifecycle regression tests | **passing** | `python3 tools/runtime_lifecycle_test.py` |
| Monid client and demo wiring tests | **9/9 passing** | `python3 tools/monid_client_test.py` |
| Blender end-to-end smoke test | **passing** | `blender -b --python tools/blender_smoke_test.py` |

The interaction harness simulates renderer clicks and text input against the same runtime used by the Blender UI. It covers state updates, two-way bindings, form state, assistant/open-url/custom events, query re-run on state change, mutation execution, and mutation failure stopping the remaining action plan. The lifecycle regression tests additionally cover dependent queries, indirect state dependencies, cycle blocking, failed-dependency behavior, mutation argument resolution, refresh intervals, coroutine-based async queries/mutations, stale async-result discard, mutation action-plan continuation, form validation enforcement, structured error emission/recovery, edit-patch merging, and state-store retention when a patch deletes a declaration.

## Install and run

Requires Blender 4.2 or newer. Developed and verified on Blender 4.5 LTS.

1. Download `openui_blender_addon.zip` from the latest release, or build it locally:
   ```bash
   python3 tools/package_addon.py
   ```
   Local builds create `dist/openui_blender_addon.zip`.
2. In Blender, open **Edit → Preferences → Add-ons → Install from Disk**.
3. Select `openui_blender_addon.zip` and enable **OpenUI Generative UI Renderer**.
4. Open the 3D Viewport sidebar with `N`, choose the **OpenUI** tab, and click **Stream Demo**.
5. Optional live Monid generation: create a Monid API key, then start Blender with `MONID_API_KEY` set in the environment. The key is never stored in this repository or written to the add-on. Without a key, use **Replay cached Monid result** to inspect the bundled offline flow.
6. Use the generated controls:
   - **Dramatic / Soft / Studio** change key-light energy.
   - **Cool rim / Warm fill** change light colors.
   - **Camera buttons** move the Blender camera.
   - **Clay / Metal / Glass / Ember** change the product material.
   - **Add torus/cube/sphere** adds scene geometry and refreshes the live scene query.
   - **Generate with Monid** runs an async mutation through Monid's Tripo `/text-to-model/h-series` endpoint, downloads the generated GLB, imports it on Blender's UI thread, and displays the run ID/cost/import status in the panel. A standard textured generation is expected to cost about $0.20 with the configured $0.30 cap.
   - **Replay cached Monid result** imports a small bundled sample asset and displays cached run metadata without credentials or network access.
   - **Save snapshot** runs a mutation that writes `openui_scene_snapshot.json` and updates the mutation status live.
   - **Copy studio brief** uses the custom clipboard action.
   - **Render PNG** writes `openui_studio_render.png` next to the current Blender working directory.
   - The director form demonstrates two-way input binding, validation errors, and a `continue_conversation` host event.

For a quick prepared development session:

```bash
blender --python tools/dev_gui.py
```

## Architecture

```text
OpenUI token stream
  → vendored OpenUI Lang parser/evaluator (MIT)
  → host runtime: persistent state/forms, edit merge, dependency-aware async data lifecycle, action plans
  → recursive Blender UILayout renderer
  → host action/tool registry: lights, camera, materials, geometry, render, scene stats, Monid asset generation
```

Original renderer/host code is in `addon/openui_blender/`:

- `runtime.py` — stream/edit lifecycle, interaction state, validation, form payload construction, query/mutation execution, structured host errors, host events.
- `ui.py` — recursive component renderer for OpenUI elements using native Blender widgets.
- `operators.py` — Blender operators, streaming playback, input/select editing, action dispatch.
- `scene_actions.py` — Blender-native custom actions and the `sceneStats` query tool.
- `monid_client.py` — stdlib-only Monid API client with async run polling, provider-error handling, cost caps and safe model download.
- `monid_actions.py` — async Tripo generation mutation, cached offline replay, GLB import/normalization, and generated-scene integration.
- `panel.py` — OpenUI sidebar panel, status, errors, host-event display.
- `blender_library.json` — component/action schema for the Blender target.
- `demo_program.oui` — streaming Lighting Director interface definition.

The parser/evaluator in `addon/openui_blender/vendor/genui` is vendored from the MIT-licensed Python OpenUI implementation by Aditya Kumar Singh (`LICENSE-genui` included). OpenUI specification fixtures are vendored from Thesys' MIT-licensed OpenUI repository (`spec/LICENSE-openui`). The Blender renderer, runtime host integration, demo, and interaction harness are original to this project.

## Implemented OpenUI surface

- Incremental UTF-8 token streaming with partial parse results.
- Root/entry validation, diagnostics, and deterministic serialization through the vendored language implementation.
- State defaults and user-state persistence across reparse/restream.
- Two-way `Input` bindings and Blender-native input editing dialogs.
- `Select`/`SelectItem` binding through Blender enum popups.
- `Form` scoping and form-state payloads, including page-level fields and `$state` values.
- `Action`, action references, conditional actions, `Set`, `Reset`, `Run`, `ToAssistant`, and `OpenUrl`.
- Custom actions dispatched to host-registered Blender handlers.
- Edit-mode patch application through `runtime.apply_patch()`, including replacement/add/delete/orphan collection and state-store retention.
- Dependency-aware queries, including indirect `$state` dependencies, dependent-query cascading, cycle blocking, refresh intervals, and structured `query-cycle` errors.
- Synchronous host tools for main-thread Blender scene access, plus coroutine/Future tools resolved asynchronously off the UI thread.
- Async query semantics: duplicate in-flight calls are deduplicated, previous results stay visible while refetching, stale argument results are discarded, and loading/refetching/error state is exposed through the reserved snapshot keys.
- Mutations with loading/success/error results. Async mutations pause the action plan until completion; failed mutations discard the remaining action plan.
- Mutation-backed scene snapshots and clipboard export in the Blender demo.
- Monid-backed async asset generation: the network mutation resolves off the UI thread, then a Blender timer imports the downloaded GLB on the main thread.
- Cached Monid replay path for offline judging/development without shipping credentials.
- Host state listeners: changing the shot select reactively moves the Blender camera.
- Input validation rules (`required`, `email`, `url`, `numeric`, length/range/pattern) with inline field errors and submit blocking for invalid forms.
- Renderer extension hook for additional component drawers.
- Component render-error containment: a throwing drawer is replaced by an in-panel diagnostic while sibling components keep rendering.
- Structured parser/query/mutation/render error objects in the OpenUI wire shape through `runtime.error_objects()`, with change-only listener emission and explicit recovery to an empty list.
- Recoverable host errors displayed inside the panel instead of crashing Blender.

## Current boundaries

- Async coroutine/Future tools are supported, but there is no explicit cancellation token yet; superseded generations and stale argument results are discarded when they finish.
- Synchronous tools run on Blender's main thread, which is intentional for scene access. Remote or slow tools should be exposed as coroutines/Futures so the viewport remains responsive.
- Blender does not provide embedded web-style text inputs inside `UILayout`; text editing uses native Blender popup dialogs.
- `@OpenUrl` opens the host browser. The interaction harness stubs browser opening so fixtures remain headless.

## Repository layout

```text
addon/openui_blender/   installable Blender add-on
examples/               example OpenUI programs
tools/conformance.py    level-1 language fixture runner
tools/interaction_conformance.py  level-2 interaction fixture runner
tools/runtime_lifecycle_test.py   dependent query/mutation lifecycle regressions
tools/monid_client_test.py        offline Monid client and demo wiring regressions
tools/blender_smoke_test.py       Blender end-to-end smoke test
tools/dev_gui.py                  prepared local development scene
tools/package_addon.py            add-on zip builder
spec/                   vendored OpenUI specification fixtures
assets/                 demo video and screenshots
```

## License

MIT for this project. Vendored components retain their original MIT licenses and copyright notices.
