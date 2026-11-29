# AngelWings build validation

This repository contains the manual workflow for a four-platform build validation.
Each job checks out the same pinned private source revision at run time, executes
its platform build and package checks, and uploads the files directly to a
pre-created private release draft. The workflow has no publication step.

The Android package uses the build's development signing fallback. Production
signing and app download credentials are excluded. Compiler output stays on the
runner, and the workflow does not create Actions artifacts or caches.
