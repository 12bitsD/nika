# Vendored browser ES modules

Offline, zero-build runtime dependencies served under `/static/vendor/`.
Do not hand-edit these files; replace them with official upstream releases.

| File(s) | Upstream package | Version | License |
| --- | --- | --- | --- |
| `marked.esm.js` | `marked` (`lib/marked.esm.js`) | 18.4.0 | MIT (`LICENSE-marked.txt`) |
| `purify.es.js` | `dompurify` (`dist/purify.es.mjs`, renamed `.js` for MIME safety) | 3.5.0 | Apache-2.0 / MPL-2.0 (`LICENSE-dompurify.txt`) |
| `hljs-core.js`, `hljs-<lang>.js` | `@highlightjs/cdn-assets` (`es/core.min.js`, `es/languages/<lang>.min.js`) | 11.12.0 | BSD-3-Clause (`LICENSE-highlightjs.txt`) |
| `katex.mjs`, `katex.min.css`, `fonts/*` | `katex` (`dist/katex.mjs`, `dist/katex.min.css`, `dist/fonts/*`, 20 families × woff2/woff/ttf) | 0.16.22 | MIT (`LICENSE-katex.txt`, covers bundled KaTeX fonts) |
| `mermaid.min.js` | `mermaid` (`dist/mermaid.min.js`, official single-file browser bundle) | 11.12.0 | MIT (`LICENSE-mermaid.txt`) |

Python wheels include `static/vendor/*` and `static/vendor/fonts/*` (see `[tool.setuptools.package-data]` in `pyproject.toml`) so offline math fonts load from the installed package.
