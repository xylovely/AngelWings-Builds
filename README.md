# AngelWings draft builds

The private source repository dispatches this workflow when a version tag is
pushed. The workflow verifies the encrypted request against the source tag and
default branch, then creates or reuses a release draft for that revision.
Windows, macOS, Android, and iOS jobs upload verified packages directly to the
private draft. It has no publication step.

GitHub Apps grant access to one repository each and issue short-lived tokens.
The Android package uses development signing. Compiler output stays on the
runner, and the workflow does not create Actions artifacts or caches.
