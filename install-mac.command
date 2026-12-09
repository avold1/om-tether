#!/bin/bash
cd "$(dirname "$0")"
echo "=== OM Tether: install ==="
if ! command -v python3 >/dev/null 2>&1; then
  echo "Python 3 is not installed."
  echo "Download it from https://www.python.org/downloads/ , install it, and run this file again."
  read -n 1 -s -r -p "Press any key to close"
  exit 1
fi
python3 --version
echo "Creating a private Python environment in this folder (.venv) ..."
python3 -m venv .venv || { echo "Could not create .venv"; read -n 1 -s -r; exit 1; }
echo "Installing the required packages ..."
.venv/bin/python -m pip install --upgrade --quiet pip olympuswifi requests pillow
echo
echo "Done. Start OM Tether with start-mac.command"
echo "The first time, macOS may ask whether Python may accept incoming connections: choose Allow"
echo "(live view from the camera comes in that way)."
read -n 1 -s -r -p "Press any key to close"
