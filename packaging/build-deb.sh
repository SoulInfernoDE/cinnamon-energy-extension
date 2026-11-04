#!/bin/sh
# Builds build/cinnamon-energy-extension_<version>_all.deb without debhelper.
set -e
VERSION="${1:?version}"
MAINTAINER="${DEB_MAINTAINER:-Soul Inferno DE <SoulInfernoDE@users.noreply.github.com>}"
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
STAGE="$ROOT/build/deb"

rm -rf "$STAGE"
make -C "$ROOT" install DESTDIR="$STAGE" >/dev/null
install -d "$STAGE/DEBIAN"
sed -e "s/@VERSION@/$VERSION/" -e "s/@MAINTAINER@/$MAINTAINER/" \
    "$ROOT/packaging/debian/control" > "$STAGE/DEBIAN/control"
for script in preinst postinst postrm; do
    install -m 755 "$ROOT/packaging/debian/$script" "$STAGE/DEBIAN/$script"
done
echo /etc/xdg/autostart/cinnamon-energy-daemon.desktop > "$STAGE/DEBIAN/conffiles"
find "$STAGE" -name __pycache__ -prune -exec rm -rf {} +

dpkg-deb --root-owner-group --build "$STAGE" "$ROOT/build/cinnamon-energy-extension_${VERSION}_all.deb"
