# AngelWings builds

The private source repository dispatches this workflow when a version tag is
pushed. The workflow verifies the encrypted request against the source tag and
default branch, then creates or reuses a release draft for that revision.
Windows, macOS, Android, and iOS jobs upload verified packages directly to the
private draft. Tag pushes use development signing. A manual production request
has to come from the trusted dispatcher and include all four platforms. The
production workflow runs analysis and tests in parallel with packaging and
requires both to pass before publishing.

GitHub Apps grant access to one repository each and issue short-lived tokens.
Compiler output stays on the runner, and the workflow does not create Actions
artifacts or caches.

Configure a GitHub Actions environment named `production` that permits
deployments from `main` only. Set `RELEASE_READ_TOKEN`, `ANDROID_KEYSTORE_B64`,
`ANDROID_STORE_PASSWORD`, `ANDROID_KEY_ALIAS`, and `ANDROID_KEY_PASSWORD` as
environment secrets. Set `ANDROID_RELEASE_CERT_SHA256` as an environment
variable. The download token must have read-only access to the private release
repository. Use the same Android keystore and fingerprint for future releases.

Production jobs stage separately named attachments on the private draft. The
publisher verifies that the required packages and any Windows update index came
from the same run attempt. It replaces the validation attachments, checks the
final names and hashes, and publishes the draft. Rerun all jobs if a production
attempt needs to be retried.

If a production request repeats an already published tag for the same source
commit, the workflow verifies the destination tag and published attachment
hashes, then finishes during preparation.
