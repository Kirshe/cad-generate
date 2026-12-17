# Bundled model viewer

`model-viewer.min.js` is the unmodified `package/dist/model-viewer.min.js` from
[`@google/model-viewer@4.1.0`](https://registry.npmjs.org/@google/model-viewer/-/model-viewer-4.1.0.tgz).
The tarball was checked against the npm distribution metadata (both hashes):

- SHA-1: `c1d9e1d633845b7be93c822b570fba28850f4684`
- SRI: `sha512-7WB/jS6wfBfRl/tWhsUUvDMKFE1KlKME97coDLlZQfvJD0nCwjhES1lJ+k7wnmf7T3zMvCfn9mIjM/mgZapuig==`
- Extracted JS SHA-256: `8367184a607fbe07a78b650c0d359e5ebbd96f7e2b22f95f761f559b63430386`

The corresponding npm tarball's source map identifies the bundled packages
below; versions are visible in their bundled source contents. Each license is
copied verbatim from the corresponding pinned npm package.

| Package | License | Local notice |
| --- | --- | --- |
| `@google/model-viewer` 4.1.0 | Apache-2.0 | [model-viewer.LICENSE](model-viewer.LICENSE) |
| `three` 0.174.0 | MIT | [three-0.174.0.LICENSE](three-0.174.0.LICENSE) |
| `@monogrid/gainmap-js` 3.1.0 | MIT | [monogrid-gainmap-js-3.1.0.LICENSE](monogrid-gainmap-js-3.1.0.LICENSE) |
| `@lit/reactive-element` 2.0.4 | BSD-3-Clause | [lit-reactive-element-2.0.4.LICENSE](lit-reactive-element-2.0.4.LICENSE) |
| `lit-element` 4.1.1 | BSD-3-Clause | [lit-element-4.1.1.LICENSE](lit-element-4.1.1.LICENSE) |
| `lit-html` 3.2.1 | BSD-3-Clause | [lit-html-3.2.1.LICENSE](lit-html-3.2.1.LICENSE) |

The UI uses the bundled renderer with its built-in lighting and an uncompressed
workspace GLB. It does not configure AR, external environment maps, or remote
decoders. The local content security policy restricts network connections to the
workbench's own origin.
