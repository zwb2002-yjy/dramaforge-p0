# Model support matrix

Generated from `backend/app/providers/model_catalog/` and optional redacted Binding status.
Provider capabilities are recorded independently of the Workbench product subset.
A verified Binding and quality evidence are workspace-specific.

| Provider | Model / revision | Lifecycle | Media | References | Duration | Resolution / size | Account | Executable | Certified |
|---|---|---|---|---|---|---|---|---|---|
| agnes | `agnes-image-2.1-flash` / `v3` | active | image | reference_image ≤ 1 | — | 1K | workspace-specific | no (MODEL_OFFICIAL_EVIDENCE_GAP) | workspace-specific |
| agnes | `agnes-image-2.5-flash` / `cn-2026-11-03-r1` | active | image | reference_image ≤ 1 | — | 1K, 2K, 3K, 4K | workspace-specific | requires verified Binding | workspace-specific |
| agnes | `agnes-video-2.5-flash` / `cn-2026-11-03-r1` | active | video | first_frame ≤ 1, last_frame ≤ 1, reference_audio ≤ 3, reference_image ≤ 5 | 4–12 | 720P | workspace-specific | requires verified Binding | workspace-specific |
| minimax | `MiniMax-H3` / `v4` | active | video | first_frame ≤ 1 | — | — | workspace-specific | no (MODEL_OFFICIAL_EVIDENCE_GAP) | workspace-specific |
| minimax | `image-01` / `v3` | active | image | reference_image ≤ 1 | — | 1024x1024 | workspace-specific | no (MODEL_OFFICIAL_EVIDENCE_GAP) | workspace-specific |
| openai_compatible_media | `@contract/openai-images-v2` / `v1` | active | image | none documented | — | 1024x1024 | workspace-specific | no | workspace-specific |
| openai_compatible_media | `@contract/openai-image-v1` / `v2` | active | image | reference_image ≤ 1 | — | 1024x1024 | workspace-specific | no (DYNAMIC_MODEL_CAPABILITY_UNVERIFIED) | workspace-specific |
| openai_compatible_media | `@contract/openai-video-v1` / `v2` | active | video | first_frame ≤ 1 | 5 | 720x1280 | workspace-specific | no (DYNAMIC_MODEL_CAPABILITY_UNVERIFIED) | workspace-specific |
| openai_compatible_media | `@contract/sglang-h3-fl2va-v1` / `v2` | active | video | first_frame ≤ 1, last_frame ≤ 1 | — | — | workspace-specific | no (DYNAMIC_MODEL_CAPABILITY_UNVERIFIED) | workspace-specific |
| openai_compatible_media | `@contract/sglang-h3-ref2va-v1` / `v3` | active | video | reference_audio ≤ 3, reference_image ≤ 9, reference_video ≤ 3 | 5 | 9:16, 16:9 | workspace-specific | no (DYNAMIC_MODEL_CAPABILITY_UNVERIFIED) | workspace-specific |
| openai_compatible_media | `@contract/sglang-h3-t2v-v1` / `v2` | active | video | none documented | 5 | — | workspace-specific | no (DYNAMIC_MODEL_CAPABILITY_UNVERIFIED) | workspace-specific |
| openai_compatible_media | `@contract/openai-speech-wav` / `v1` | active | voice | none documented | — | — | workspace-specific | no | workspace-specific |
| volcengine | `doubao-seedance-1-0-pro-250528` / `v2` | active | video | first_frame ≤ 1 | — | — | workspace-specific | no (MODEL_OFFICIAL_EVIDENCE_GAP) | workspace-specific |
| volcengine | `doubao-seedance-2-0-260128` / `v3` | active | video | first_frame ≤ 1 | — | — | workspace-specific | no (MODEL_OFFICIAL_EVIDENCE_GAP) | workspace-specific |
| volcengine | `doubao-seedream-4-0-250828` / `v3` | active | image | reference_image ≤ 1 | — | 2048x2048 | workspace-specific | no (MODEL_OFFICIAL_EVIDENCE_GAP) | workspace-specific |

No account verification or certification is inferred from a catalog manifest.
