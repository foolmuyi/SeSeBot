#!/usr/bin/env bash
set -euo pipefail

project_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
cd -- "$project_dir"

if ! command -v apt-get >/dev/null 2>&1; then
    printf 'This installer requires Ubuntu/Debian with apt-get.\n' >&2
    exit 1
fi

apt_command=(apt-get)
if (( EUID != 0 )); then
    if ! command -v sudo >/dev/null 2>&1; then
        printf 'System package installation requires sudo. Run as a user with sudo access.\n' >&2
        exit 1
    fi
    apt_command=(sudo apt-get)
fi

printf 'Installing Python, FFmpeg and gifsicle from the system package repositories...\n'
"${apt_command[@]}" update
"${apt_command[@]}" install -y --no-install-recommends python3 python3-venv ffmpeg gifsicle

printf '\nPreparing the Python virtual environment and installing requirements...\n'
python3 -m venv "$project_dir/venv"
"$project_dir/venv/bin/python" -m pip install -r "$project_dir/requirements.txt"

printf '\nInstallation complete. Follow README.md to configure and run the bot.\n'
