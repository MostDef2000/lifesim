# Vendored three.js

Pinned copy of **three@0.180.0** (exact) used by the opt-in 3D island
(`backend/app/web/world3d/`). Runtime imports are relative and same-origin:
the edge CSP `script-src 'self'` blocks inline import maps and external
script fetches.

- Package: `three@0.180.0` (npm registry)
- Source: https://registry.npmjs.org/three/-/three-0.180.0.tgz
- Tarball sha256:
  `ad66d724565ee29a2467277fa84daa5ed0211d6b8d446e9ef29f6bae0cd14144`
- Upstream: https://github.com/mrdoob/three.js (MIT, see `LICENSE`)

## Files and sha256

| File | sha256 |
| --- | --- |
| `three.core.js` | `eb077d2417f61d3e6d9264c317cabc4ea35769ed6b0ab533067292a550784c20` |
| `three.module.js` | `c8211c69345d2e9949dc7a8ac969380497aa0600a5a8ac6a459c8cd02dd9cb8a` |
| `three.webgpu.js` | `c6b225365368fc052bd96ebfae1363324ea526e59f15a60e201e1257c3adc12f` |
| `three.tsl.js` | `665484364e4c5e021bb0d8360f3ef6afb18476586e61f4ca1a0ad4b0878d0f07` |
| `addons/utils/BufferGeometryUtils.js` | `748066188940e858e5d48985866e84a6e6691fc31776ea59d9d89c1a7f6fe6cd` |
| `LICENSE` | `bfe119ea4fd413f5f7ca3fcd63adb0c4a073ed39daa2fe7d3e6b769e21272601` |

Files match the upstream tarball entries except for the two import changes below
(`package/build/*`, `package/examples/jsm/utils/BufferGeometryUtils.js`,
`package/LICENSE`); `tests/m479` re-verifies the hashes.

## CSP compatibility review

- `three.tsl.js:6`: `from 'three/webgpu'` → `from './three.webgpu.js'`
  so the browser can resolve TSL without an inline import map.
- `addons/utils/BufferGeometryUtils.js:12`: `from 'three'` →
  `from '../../three.module.js'` for the same reason. The 4A scene does not use it.
- `three.webgpu.js:73333`: external Greggman debug import → unchanged.
  It is inside an upstream block comment, so CSP has no external fetch to block.
