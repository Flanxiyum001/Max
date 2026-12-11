# Device-bound web sessions and passkey step-up (issue #33, first slice)

Scope: the web orb (`max_core.web`), which is today's remote client.

## Sessions
- Login creates a server-side record per browser/device (`web-sessions.json`
  in the data folder; only SHA-256 hashes of session ids, never synced).
- Cookie: `<session id>.<expiry>.<HMAC>`. A valid signature is not enough;
  the record must still exist. Logout deletes it, so a copied cookie dies too.
- Owner can list devices and sign out one, or all (`/api/security`,
  `/api/sessions/{id}/revoke`, `/api/sessions/revoke-all`). At most 20 sessions;
  the oldest drop off.
- Existing cookies from before this change stop working: sign in once more.

## Passkeys
- Needs `MAX_WEB_ORIGIN` = the exact origin (https, or http on localhost).
- Registration from a signed-in session, `userVerification=required`, no
  attestation. Only the first passkey can be added this way; adding a second
  while one exists is refused until a step-up-protected flow exists.
- Once a passkey exists (or `MAX_WEB_PASSKEY_REQUIRED=yes`), *allowing* an
  approval requires a fresh assertion. The challenge is random, single-use,
  expires in 120 s and is bound to session + job + approval id. Origin, RP ID,
  user verification, signature and sign count (clone detection) are verified
  by py_webauthn. Denying never needs a passkey. Text or voice "yes" never
  substitutes. Forced with no origin configured, allowing fails closed.
- `web-passkeys.json` (public keys and counters only) is synced to Max-memory
  so a Render redeploy doesn't silently drop step-up.

## Not done (rest of #33)
Desktop/Windows Hello, Arch TPM2 and iPhone native clients; remote relay/mTLS;
short rotating sessions with audience/scope; passkey removal and adding a second
passkey behind step-up; lost-device recovery when the only passkey is lost
(today: delete `web-passkeys.json` on the server); offline iPhone approvals;
binding the step-up into the MAX Trust grant itself (Core task approvals);
real-device testing.
