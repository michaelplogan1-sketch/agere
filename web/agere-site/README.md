# Agere website

Run `npm ci` and `npm run build` from this directory. The build writes to
`clinical_core/agere/site_dist`. Agere serves the packaged website at `/` and
`/site/` when a connected workspace is available.

The evidence explorer uses three illustrative cases defined in
`src/evidenceExamples.js`. Opening records and switching cases use local state.
Open Agere goes to the ordinary same-origin `/ask` workflow. An existing
`?context=ANS-…` link can resume that answer in Ask.

The scorecard summarizes the completed 40-question synthetic benchmark on
`2aa6f593`. It reports total metered model cost across 40 answers for each arm.
Exact citations were scored on the 27 tasks that required them. The site ships
aggregate scores only.

The architecture explainer reads its component descriptions and pinned code links
from `src/stackComponents.js`. Route counts come from the same matched benchmark
as the scorecard.

The hero artwork was generated with ImageGen and encoded as WebP. It contains
no patient records.

## GitHub Pages

Run `npm run build:pages` to produce `dist-pages/` for
[the public Agere site](https://michaelplogan1-sketch.github.io/agere/).
Publish the contents of `dist-pages/` at the root of the `gh-pages` branch.
The build assembles the interactive guide, authored synthetic examples, benchmark
aggregates, and the allowlisted public assets. The public site's Run locally
links open the GitHub setup guide.
