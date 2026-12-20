# Contributing

Pull requests and issues are welcome.

**Before your first contribution read [CLA.md](CLA.md).** Every commit must end with the Signed-off-by: and CLA: I agree to CLA.md lines. The code is under the PolyForm Noncommercial License; commercial use is by separate agreement (see [COMMERCIAL.md](COMMERCIAL.md)).

- Fork, branch from `main`, open a pull request. Keep a change focused.
- Run the tests for the area you touched: `python -m unittest <module>` in `services/aiye-local-executor`.
  Some tests assume the original author's Windows setup; see the README. A failure you did not cause is fine to mention.
- Never commit keys, tokens, `.env` files, personal paths, hostnames or IP addresses. Use placeholders.
- Keep host and project names generic; real machines go in your local config, not in the repo.