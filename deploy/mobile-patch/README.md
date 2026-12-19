# QuantDinger Mobile 7.1.1 local patch

Adds the local IBKR account-summary patch on top of the upstream 7.1.1 mobile image.

## Why
The upstream `CredentialDetail` snapshot branch ignores the backend `data.account`
field returned by `GET /api/account/snapshot`. The local backend returns `account`
for IBKR (equity / cash / buying_power / currency), so the mobile account detail
page needs `x.value = m.account || null` in the snapshot branch to display those
cards.

## Build and deploy
```bash
docker build -t quantdinger-mobile:local-patched-7.1.1 deploy/mobile-patch
# .env: MOBILE_IMAGE=quantdinger-mobile, MOBILE_TAG=local-patched-7.1.1, MOBILE_PULL_POLICY=never
docker compose up -d mobile
```

## Upgrading the base image
`/assets/*` is immutable-cached by hash, so never overwrite the original
`CredentialDetail-<hash>.js`. Copy the new chunk to `<name>-patched.js`, point
`importmap.html` at it, and update the variable name if minification renamed
the account-summary ref (`y` in 6.3.1, `x` in 7.1.1).
Keep the previous `local-patched` image for rollback.
