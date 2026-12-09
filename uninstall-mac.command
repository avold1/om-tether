#!/bin/bash
cd "$(dirname "$0")"
echo "=== OM Tether: uninstall ==="
echo
echo "This removes:"
echo " - the Python environment in this folder (.venv)"
echo " - OM Tether's own data in ~/Library/Application Support/OMTether (log and transfer list)"
echo
echo "Your transferred photos are NOT touched."
echo
read -r -p "Continue? (y/n) " OK
[ "$OK" = "y" ] || [ "$OK" = "Y" ] || exit 0
rm -rf .venv "$HOME/Library/Application Support/OMTether"
echo
echo "Done. Move this folder to the Trash to remove OM Tether completely."
read -n 1 -s -r -p "Press any key to close"
