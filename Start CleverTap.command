#!/bin/bash
cd -- "$(dirname -- "$0")" || exit 1
fail() {
  echo "Setup or run stopped. Review the error above, then reopen the launcher to try again."
  read -r -p "Press Enter to close..."
  exit 1
}
export UV_UNMANAGED_INSTALL="$PWD/.local-tools/uv"
export UV_PYTHON_INSTALL_DIR="$PWD/.local-tools/python"
if [ ! -x "$UV_UNMANAGED_INSTALL/uv" ]; then
  echo "Downloading the private runtime manager (no Python installation needed)..."
  installer="$(mktemp)" || fail
  trap 'rm -f "$installer"' EXIT
  curl --proto '=https' --tlsv1.2 -LsSf \
    https://astral.sh/uv/0.13.13/install.sh -o "$installer" || fail
  sh "$installer" || fail
  rm -f "$installer"
  trap - EXIT
fi
echo "Preparing private Python and packages. First launch may take a few minutes..."
"$UV_UNMANAGED_INSTALL/uv" run --no-project --managed-python --python 3.11 \
  --with-requirements requirements.txt python run_local.py || fail
