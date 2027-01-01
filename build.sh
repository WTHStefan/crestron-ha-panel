#!/bin/sh
# Builds archive/crestron-ha-panel.ch5z (the app for the panel) and puts
# Crestron's library in www/crestron, which is not part of this repository.
set -e
cd "$(dirname "$0")"
[ -f app/config.js ] || { echo "Copy app/config.example.js to app/config.js and fill it in first."; exit 1; }
LIB=node_modules/@crestron/ch5-crcomlib/build_bundles/umd/cr-com-lib.js
[ -f "$LIB" ] || { echo "Run 'npm install' first."; exit 1; }
rm -rf dist archive
mkdir -p dist archive
cp app/index.html app/config.js "$LIB" dist/
cp "$LIB" www/crestron/
npx ch5-cli archive -p crestron-ha-panel -d dist -o archive
