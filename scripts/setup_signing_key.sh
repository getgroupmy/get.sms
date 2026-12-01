#!/bin/bash
# Creates the Gateway app's release signing key, ONCE, and stores it in the
# GitHub repository's Actions secrets, where .github/workflows/gateway.yml uses
# it. Run it on your own computer (the Mac mini): the private key goes from
# here straight to GitHub's encrypted secrets and never through anything else.
#
#   scripts/setup_signing_key.sh             create the key and set the secrets
#   scripts/setup_signing_key.sh --replace   make a NEW key (phones must then
#                                            uninstall the app and pair again)
#
# Needs the GitHub CLI, signed in: brew install gh && gh auth login
#
# Every APK signed with this key installs over the previous one. KEEP THE BACKUP
# it makes (~/get.sms-signing): if the key is lost, the next build cannot update
# the app on the phones; they have to uninstall it and pair again.
set -euo pipefail

REPO="${GETSMS_REPO:-getgroupmy/get.sms}"
DIR="$HOME/get.sms-signing"
ALIAS="getsms"

say() { printf '\033[1m==>\033[0m %s\n' "$*"; }
die() { printf '\033[31mError:\033[0m %s\n' "$*" >&2; exit 1; }

command -v gh >/dev/null 2>&1 || die "the GitHub CLI is needed: brew install gh && gh auth login"
command -v openssl >/dev/null 2>&1 || die "openssl is needed"
gh auth status >/dev/null 2>&1 || die "sign in to GitHub first: gh auth login"

existing="$(gh secret list -R "$REPO" 2>/dev/null | awk '{print $1}' | grep -c '^ANDROID_KEYSTORE_BASE64$' || true)"
if [ "$existing" != 0 ] && [ "${1:-}" != "--replace" ]; then
  die "$REPO already has a signing key (ANDROID_KEYSTORE_BASE64). Replacing it means every phone must uninstall
the app and pair again. To do that anyway: $0 --replace"
fi
if [ -e "$DIR/getsms-release.p12" ] && [ "${1:-}" != "--replace" ]; then
  die "$DIR/getsms-release.p12 already exists. Use it (see the README) or run with --replace."
fi

mkdir -p "$DIR"
chmod 700 "$DIR"
umask 077
STAMP="$(date +%Y%m%d-%H%M%S)"
WORK="$(mktemp -d "$DIR/new.XXXX")"

say "Creating a 4096-bit release key (valid 30 years)"
PASS="$(openssl rand -hex 24)"
openssl req -x509 -newkey rsa:4096 -sha256 -days 10950 -nodes \
  -subj "/CN=get.sms Gateway/O=GET group" \
  -keyout "$WORK/key.pem" -out "$WORK/cert.pem" 2>/dev/null
openssl pkcs12 -export -name "$ALIAS" -inkey "$WORK/key.pem" -in "$WORK/cert.pem" \
  -out "$WORK/getsms-release.p12" -passout "pass:$PASS"
rm -f "$WORK/key.pem"  # the private key now lives only inside the password-protected keystore

if [ -e "$DIR/getsms-release.p12" ]; then  # --replace: keep the old one, renamed
  mv "$DIR/getsms-release.p12" "$DIR/getsms-release.replaced-$STAMP.p12"
  [ -e "$DIR/password.txt" ] && mv "$DIR/password.txt" "$DIR/password.replaced-$STAMP.txt"
fi
mv "$WORK/getsms-release.p12" "$DIR/getsms-release.p12"
mv "$WORK/cert.pem" "$DIR/certificate.pem"
printf '%s\n' "$PASS" > "$DIR/password.txt"
rmdir "$WORK"
FINGERPRINT="$(openssl x509 -in "$DIR/certificate.pem" -noout -fingerprint -sha256 | cut -d= -f2)"
cat > "$DIR/README.txt" <<EOF
get.sms Gateway app: release signing key (made $STAMP)

getsms-release.p12  the keystore (PKCS12), alias: $ALIAS
password.txt        its password (store and key password are the same)
certificate.pem     the public certificate
SHA-256             $FINGERPRINT

GitHub Actions secrets of $REPO hold the same key:
ANDROID_KEYSTORE_BASE64, ANDROID_KEYSTORE_PASSWORD, ANDROID_KEY_ALIAS, ANDROID_KEY_PASSWORD.

Keep a copy of this folder somewhere safe (password manager, encrypted backup).
If it is lost, a new key means every phone must uninstall the app and pair again.
EOF

say "Storing it in $REPO's Actions secrets"
base64 < "$DIR/getsms-release.p12" | tr -d '\n' | gh secret set ANDROID_KEYSTORE_BASE64 -R "$REPO"
printf '%s' "$PASS" | gh secret set ANDROID_KEYSTORE_PASSWORD -R "$REPO"
printf '%s' "$ALIAS" | gh secret set ANDROID_KEY_ALIAS -R "$REPO"
printf '%s' "$PASS" | gh secret set ANDROID_KEY_PASSWORD -R "$REPO"
unset PASS

say "Done. Certificate SHA-256: $FINGERPRINT"
cat <<EOF

Next:
  1. Back up $DIR now (password manager or encrypted backup). Not in git, not in chat.
  2. Build a signed APK: gh workflow run gateway.yml -R $REPO
     (or push any change under gateway/). On main it is also published as the
     gateway-latest release, so the console's "Fetch from GitHub" works.
  3. In the console: Changelog → Build new APK (or Phones → Gateway app → Fetch from GitHub).
  4. Phones that have an older build (signed with another key) uninstall it once,
     install the new one from /app and pair again. After that, updates install over it.
EOF
