# Third-party notices

DramaForge is distributed under Apache License 2.0. Its dependency manifests
(`backend/pyproject.toml`, `backend/uv.lock`, `frontend/package.json`, and
`frontend/package-lock.json`) are the authoritative inventory of bundled
software dependencies for a source revision.

Release automation generates a machine-readable SPDX SBOM. Review that SBOM and
the license files shipped by each dependency before redistributing a built
image. Provider services, optional local models, voices, fonts, input media and
generated media are not relicensed by DramaForge.

The empty project lobby can play a bundled example, `frontend/public/examples/lantern-scene.mp4`.
It is the synthetic lantern scene recorded in DramaForge's EV199 acceptance run.
`lantern-scene.webp` is a still from that video. The example is displayed as sample
media and is not added to a user's projects or production history.

Any optional third-party model or evaluator added by an operator remains the
operator's responsibility for provenance, license, training-data terms and
permitted use.
