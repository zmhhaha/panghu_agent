# Mixed composition technical fixture

This bounded synthetic fixture creates no author/model requests, production jobs
or user film. Its optional export writes a small technical MP4. It exercises the real pinned HyperFrames core, the formal opaque
module realms and native software drawing contexts. It is not artistic acceptance
or a new e07 evaluation.

The three adjacent shots use Canvas + SVG, Three + a real CanvasTexture + SVG, and
SVG. Two transparent transition modules overlap their boundaries. The Three shot
projects ordinary world-to-clip matrix data to SVG markers. A geometry-owner
raycast hides a marker behind a nearer plane; an explicit overlay remains visible.
The texture canvas, texture, geometry, materials and renderer have owned cleanup;
dispose-event counters must each equal one before the realm can close successfully.

`film_composition.mjs` is an optional pinned asset. It grants no contexts, engines,
clock or cross-realm depth. `createComposition` owns up to 32 ordered browser
layers and up to 256 cleanup callbacks, but does not enlarge any surrounding
context, time, memory or source budgets. Ordinary data is copied into the author
module; live Three objects or textures are never passed between opaque realms.

Run from the repository root, with an existing runtime JSON used only as a package
input. The output directory must be new. `probe.mjs` and `diagnostics.mjs` accept
`--packages`, `--browser` and `--hyperframes-dist` to select already installed
dependencies; they do not download runtimes. Their Windows defaults reuse the
local dependencies used for earlier formal-realm technical probes.

```powershell
python video_workbench/examples/mixed-rendering-probe/build_probe.py --runtime-json D:/probe/runtime.json --output D:/probe/complete/bundle
node video_workbench/examples/mixed-rendering-probe/probe.mjs --bundle D:/probe/complete/bundle --expected-sha <printed-bundle-sha256> --out D:/probe/complete/pixels
```

The seek probe visits 22 frames including both sides of boundaries, random/reverse
re-entry, repeated frames and five fresh reconstructions. It compares complete
PNG bytes, verifies real Canvas2D and SwiftShader WebGL2 observations, checks idle
pixels and requires zero remaining iframes/pending cleanup. The optional
`--expect-order-defect` records the pre-fix failure without claiming success.

For contribution diagnostics, build variants `complete`, `no-texture`, `no-svg`,
`no-geometry` and `owner-overlay` under a common root, using `--variant`, then run:

```powershell
node video_workbench/examples/mixed-rendering-probe/diagnostics.mjs --root D:/probe/components --out D:/probe/components/pixels
```

Diagnostics compare actual pixels and bounds for each omission, an analytically
projected world marker, an occluded marker, an explicit foreground overlay and a
fixed screen marker. No technical counter or engine declaration substitutes for
the pixel comparisons. Local results do not establish ARM image execution,
production admission, continuous artistic review or unchanged user-film quality.

The same frozen bundle can also pass through the existing full-project export
entry, without creating a production operation. This writes a small synthetic
MP4 and receipts outside the repository, runs the ordinary capture/PNG stream
encoder/media checks, then independently repeats ffprobe and full decoding:

```powershell
python video_workbench/examples/mixed-rendering-probe/export_probe.py --bundle D:/probe/complete/bundle --expected-sha <printed-bundle-sha256> --out D:/probe/complete/export
```

The export summary distinguishes installed local tools from the retained runtime
fingerprint used for packaging, and records the actual per-realm context counts,
zero pending RAF observations and final cleanup. Keep generated PNG/MP4 outputs
outside the source tree; they are technical evidence, not application fixtures.

Persistent root order is established when each new iframe first joins the DOM,
using the manifest's scene order followed by transition order. Inserting a new
unconnected iframe before a retained one avoids reloading mounted documents and
avoids Chromium SVG layout-cache changes observed when moving connected iframes.
The trusted host also orders its real roots before invoking any renderAt call.
