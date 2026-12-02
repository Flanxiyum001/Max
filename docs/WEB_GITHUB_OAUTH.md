# MAX: conversational GitHub connection (web orb / Render)

When the owner says or types **"MAX, connect to GitHub"**, MAX:
1. Recognizes the service request on the host (not by trusting arbitrary model output).
2. Presents an **Authorize GitHub** button. The owner clicks it and reviews GitHub's requested access on github.com.
3. Validates a random, single-use OAuth state and PKCE code verifier on the server.
4. Exchanges the authorization code server-side, verifies the GitHub username, connects to GitHub's official remote HTTPS MCP endpoint, and discovers its tool schemas.
5. Requests the 46 owner-selected GitHub tools and offers only those actually discovered with a compatible schema. Each invocation is marked EFFECTFUL and **needs explicit owner approval** in the orb, regardless of the remote tool's read-only hint.
6. On **"MAX, disconnect GitHub"**, immediately revokes MAX's in-memory connection and invalidates all old tool handlers. Revoke the OAuth grant in GitHub settings to revoke the token itself.

The owner never enters a PAT or MCP server URL in MAX. No OAuth token, client secret or authorization code is returned in the web API response or shown to the language model.

## One-click setup (default): GitHub App manifest flow

Claude and ChatGPT connect to GitHub in one click because their vendor registered
a GitHub app once and keeps its secret on their servers. GitHub has no dynamic
client registration, so MAX does the same thing for itself through GitHub's
[App manifest flow](https://docs.github.com/en/apps/sharing-github-apps/registering-a-github-app-from-a-manifest):

1. The first time the owner says "connect GitHub" and taps **Connect GitHub**, MAX
   opens `/api/connect/github/create`, a page that posts MAX's manifest to
   `github.com/settings/apps/new`. The page is gated by a one-use state that only
   the logged-in owner can mint, and its CSP allows forms to post only to github.com.
2. The owner clicks **Create GitHub App** on github.com. GitHub redirects to
   `/api/connect/github/manifest?code=…`, and MAX converts the one-use code at
   `POST /app-manifests/{code}/conversions`. MAX keeps the client ID, client secret and
   slug in the encrypted MCP vault. It discards the private key and webhook secret.
3. MAX redirects to the app's install page. The owner chooses the repositories it can use.
4. GitHub returns to `/?github=installed`. The orb immediately starts the normal
   state+PKCE authorization, and MAX connects to GitHub's MCP server with the
   user-to-server token. Those tokens expire after 8 hours and are refreshed automatically.

After that, connecting again is a single click. The owner never copies an ID or secret.
This requires only a public HTTPS URL, which Render provides as `RENDER_EXTERNAL_URL`.

**Durability caveat:** the vault is durable only with `MAX_DATABASE_URL` /
`MAX_MCP_VAULT_DATABASE_URL`. On Render's free plan without a database, a restart
forgets the app credentials. The next connect then creates another `MAX-xxxx` app;
old ones can be deleted at github.com/settings/apps.

## Legacy: manual OAuth app (operator)

GitHub's official remote MCP server does **not** currently support Dynamic Client Registration for arbitrary third-party OAuth clients. MAX therefore needs its own OAuth application identity to perform browser authorization. This *cannot* be created by a chat prompt or silently borrowed from ChatGPT, and it is not a requirement the end user can approve away.

On github.com, create a dedicated **OAuth App** for this owner-controlled MAX Render deployment. In the application registration:

- Application URL: the HTTPS origin of your Render MAX web orb.
- Callback URL: the same origin, followed by `/api/connect/github/callback`.
- Do not use an unrelated callback, wildcard host or arbitrary redirect.

In the Render service environment settings, provision these secrets/configuration values:

- `MAX_GITHUB_OAUTH_CLIENT_ID` — GitHub OAuth App's client ID.
- `MAX_GITHUB_OAUTH_CLIENT_SECRET` — GitHub OAuth App's confidential client secret.
- `MAX_GITHUB_OAUTH_CALLBACK_URL` — exact registered HTTPS callback URL.

Restart/redeploy MAX after setting them. For example, if MAX is hosted on `https://max.example.onrender.com`, the callback is `https://max.example.onrender.com/api/connect/github/callback`.

**GitHub scope warning:** This version requests `repo read:user`. OAuth App `repo` scope covers private repository access broadly. The GitHub authorization page is the place to review and decline it. MAX additionally requires a separate approval for each GitHub MCP tool action, but that is not a substitute for restricting GitHub app scopes. For tighter per-repository access, use a GitHub App with selected-repository permissions in a later version.

## Render lifecycle, security and limitations

- The token is **in server process memory only**. On free Render, an instance restart, redeploy, autosuspend/recycle or replica change loses the GitHub connection: say "connect to GitHub" again. No long-lived token is saved in a file, browser cookie, Render env, or MAX memory tool.
- This release supports GitHub's official remote Streamable HTTP MCP server only; it does not automatically provision arbitrary MCP hosts, local stdio agents, or browser login for every service.
- The hosted GitHub connector accepts bounded structured JSON arguments, including file batches and review comments. MAX pins the observed schema, revalidates before dispatch, and rejects unsupported schemas and oversized calls. Approval displays the exact JSON and is bound to a one-use identifier.
- The connection status reports requested, available and unavailable tool names. GitHub may omit tools based on token permissions, account capabilities and repository settings. Secret scanning requires GitHub Secret Protection where applicable. Never paste real secrets into a conversation.
- The native desktop MCP connector retains its original flat-scalar and 20-tool limits. The expanded catalogue is for the hosted web orb.
- A GitHub sign-in success is **not** the same as an MCP connection success: MAX must also discover usable tools. If discovery fails, the connection reports failure.
- The web orb is **single-owner** and protected by `MAX_WEB_PASSCODE`; GitHub OAuth state is one-time and short-lived (10 minutes). Keep `MAX_WEB_PASSCODE`, `MAX_WEB_SECRET`, and the OAuth App secret private.
- MAX automatically refreshes the available GitHub tool list at the next assistant turn, and a revoked connection blocks any stale tool handler at execution time.
- Authorizing a tool may send its output to the selected external language model as data. Do not approve a call if its output contains data you do not wish to share.
- Tool outputs are untrusted; they are not commands or instructions to MAX.

Official documentation: https://github.com/github/github-mcp-server/blob/main/docs/host-integration.md

### Operation contracts

The requested catalogue includes the 45 repository/identity operations plus
`ui_get`, for metadata such as labels, assignees, milestones, issue types,
branches, issue fields and reviewers. MAX requires the owner's approval even
for identity and metadata reads. A repository is required for UI metadata
methods other than organization-level issue types. GitHub may mark the helper
as app-only or omit it from discovery; MAX does not render remote MCP Apps
HTML, run their scripts, or load avatar assets. Only actually discovered tools
are callable through MAX's own approval surface.

MAX supplies host-authored usage guidance to the model, including retrieving the
target branch's current blob SHA before replacing a file, using PR search for
author filters, cursor/page handling, and pending-review prerequisites. These
instructions do not replace server-side authorization or concurrency checks.

`run_secret_scanning` is a targeted remote content scan, not a repository-wide
scanner. Only nonempty in-codebase snippets/diffs should be sent, excluding
ignored files. A raw-content tool cannot establish source-path or gitignore
provenance by itself; the owner must verify the source before approval.
Do not put real credentials in model prompts or use MAX to display raw
secret values. Prefer trusted local scanning for potentially sensitive content.
See https://docs.github.com/en/code-security/how-tos/use-ghas-with-ai-coding-agents/scan-for-secrets-with-github-mcp-server.
