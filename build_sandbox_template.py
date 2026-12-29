"""Build the coolton E2B sandbox template on Debian 13 (trixie/stable).

Matches the host OS (Debian 13) and pre-installs the toolchain + the gh/git proxy
wrappers so the sandbox can PR to github.com as coolton-agent via the host-side proxy
(https://ghproxy.tanjim.org). The real GitHub PAT never enters the sandbox.

Builds server-side via the E2B SDK. Usage:
    .venv/bin/python build_sandbox_template.py
"""

import os
import sys

from dotenv import load_dotenv
from e2b import Template

load_dotenv()

TEMPLATE_NAME = "coolton-debian13"

# Provisioning script baked into the template image. Sets up a full dev environment so the
# agent can edit coolton's own code and open PRs. GitHub auth is injected at runtime via the
# host-side proxy (https://ghproxy.tanjim.org) + a per-sandbox token (see agent/agent.py);
# the repo is cloned publicly here so the working tree is ready immediately.
COOLTON_REPO = os.environ.get("COOLTON_REPO", "https://github.com/itzmetanjim/coolton.git")

PROVISION = r"""
set -x
# A "cmd | tail -3 || echo X_FAILED" line reports cmd's failure, not tail's success
set -o pipefail
export DEBIAN_FRONTEND=noninteractive
LOG=/home/user/provision.log
exec > "$LOG" 2>&1
echo "=== provision start ==="
date

# --- base toolchain (build commands run as 'user'; use sudo for apt) ---
sudo apt-get update; echo "UPDATE_RC=$?"
sudo apt-get install -y --no-install-recommends \
    git curl ca-certificates build-essential python3 python3-pip python3-venv \
    python3-dev jq unzip gnupg lsb-release \
    neovim less ripgrep tmux zip; echo "APT_BASE_RC=$?"
# nodejs/npm come from NodeSource below, not apt (trixie's apt nodejs lags behind
# what current tooling needs — e.g. Wrangler requires Node >=22, apt's was 20.x).

# --- editor / search niceties (tolerant; don't fail the build if one is unavailable) ---
sudo apt-get install -y --no-install-recommends ripgrep neovim 2>&1 | tail -3 || echo "NICETIES_INSTALL_FAILED"

# --- GitHub CLI (latest official binary tarball; avoids apt-repo suite issues) ---
GH_VERSION=$(curl -fsSL https://api.github.com/repos/cli/cli/releases/latest | grep -oP '"tag_name": "\K[^"]+')
GH_VERSION=${GH_VERSION#v}
ARCH=$(dpkg --print-architecture)
echo "GH_VERSION=$GH_VERSION ARCH=$ARCH"
if [ -n "$GH_VERSION" ]; then
  curl -fsSL "https://github.com/cli/cli/releases/download/v${GH_VERSION}/gh_${GH_VERSION}_linux_${ARCH}.tar.gz" -o /tmp/gh.tgz
  tar -C /tmp -xzf /tmp/gh.tgz
  sudo cp "/tmp/gh_${GH_VERSION}_linux_${ARCH}/bin/gh" /usr/local/bin/gh
  sudo chmod +x /usr/local/bin/gh
  rm -rf /tmp/gh.tgz "/tmp/gh_${GH_VERSION}_linux_${ARCH}"
fi
gh --version | head -1 || echo "GH_INSTALL_FAILED"

# --- Node.js (latest current release via NodeSource, not apt — see note above) ---
curl -fsSL https://deb.nodesource.com/setup_current.x | sudo -E bash -; echo "NODESOURCE_RC=$?"
sudo apt-get install -y nodejs; echo "NODE_INSTALL_RC=$?"
node --version || echo "NODE_INSTALL_FAILED"
npm --version || echo "NPM_INSTALL_FAILED"

# --- Bun (latest, official installer; not packaged by apt at all) ---
curl -fsSL https://bun.sh/install | bash; echo "BUN_INSTALL_RC=$?"
sudo cp /home/user/.bun/bin/bun /usr/local/bin/bun 2>/dev/null || true
sudo chmod +x /usr/local/bin/bun 2>/dev/null || true
bun --version || echo "BUN_INSTALL_FAILED"

# --- uv (fast Python package/version manager; lets the agent fetch any current
#     CPython on demand instead of being pinned to whatever Debian ships) ---
curl -fsSL https://astral.sh/uv/install.sh | sh; echo "UV_INSTALL_RC=$?"
sudo cp /home/user/.local/bin/uv /usr/local/bin/uv 2>/dev/null || true
sudo cp /home/user/.local/bin/uvx /usr/local/bin/uvx 2>/dev/null || true
uv --version || echo "UV_INSTALL_FAILED"
sudo pip3 install -q --break-system-packages --upgrade pip 2>&1 | tail -2 || echo "PIP_UPGRADE_FAILED"

# --- git identity (no real token stored in the image) ---
git config --global user.name "coolton-agent"
git config --global user.email "coolton-agent@users.noreply.github.com"
git config --global init.defaultBranch main
git config --global pull.rebase false
git config --global alias.pr '!gh pr create'

# --- python data libs for the data-analysis tools (pandas, numpy, duckdb) ---
echo "--- python data libs ---"
sudo pip3 install -q --break-system-packages numpy pandas duckdb 2>&1 | tail -2 || echo "PYLIBS_INSTALL_FAILED"
python3 -c "import pandas, numpy, duckdb; print('pandas', pandas.__version__, '| duckdb', duckdb.__version__)" 2>&1 || true

# --- media and documents: emoji and image edits (ImageMagick, gifsicle, background
#     removal with rembg), video and audio (ffmpeg, yt-dlp), PDF text and pages (poppler) ---
echo "--- media tools ---"
sudo apt-get install -y --no-install-recommends imagemagick ffmpeg gifsicle poppler-utils webp \
    2>&1 | tail -3 || echo "MEDIA_APT_FAILED"
sudo pip3 install -q --break-system-packages yt-dlp pillow "rembg[cpu,cli]" 2>&1 | tail -2 || echo "MEDIA_PIP_FAILED"
# rembg fetches its model on first use; fetch it now so a background removal works offline and fast.
python3 -c "from rembg import new_session; new_session('u2net')" 2>&1 | tail -1 || echo "REMBG_MODEL_FAILED"
magick -version 2>&1 | head -1 || convert -version 2>&1 | head -1 || echo "IMAGEMAGICK_INSTALL_FAILED"
ffmpeg -version 2>&1 | head -1 || echo "FFMPEG_INSTALL_FAILED"
yt-dlp --version 2>&1 || echo "YTDLP_INSTALL_FAILED"
gifsicle --version 2>&1 | head -1 || echo "GIFSICLE_INSTALL_FAILED"
pdftotext -v 2>&1 | head -1 || echo "POPPLER_INSTALL_FAILED"

# --- XFCE desktop (computer use): Xvfb, xfce4, input/screenshot tools, VNC + noVNC,
#     fonts (otherwise screenshots render tofu boxes), and a few GUI apps. Started lazily
#     at runtime by agent/desktop_helpers.py — not at sandbox boot. ---
echo "--- desktop stack ---"
sudo apt-get install -y --no-install-recommends \
    xserver-xorg x11-xserver-utils xvfb x11-utils xauth \
    xfce4 xfce4-goodies xdotool scrot x11vnc net-tools x11-apps dbus-x11 at-spi2-core \
    fonts-dejavu fonts-liberation fonts-noto-color-emoji \
    firefox-esr chromium libreoffice gimp evince ristretto mousepad galculator \
    2>&1 | tail -5 || echo "DESKTOP_APT_FAILED"
xdotool --version 2>&1 || echo "XDOTOOL_INSTALL_FAILED"
scrot --version 2>&1 || echo "SCROT_INSTALL_FAILED"
x11vnc -version 2>&1 || echo "X11VNC_INSTALL_FAILED"

echo "--- noVNC ---"
sudo mkdir -p /opt/noVNC && sudo chown user:user /opt/noVNC
git clone -b e2b-desktop https://github.com/e2b-dev/noVNC.git /opt/noVNC 2>&1 | tail -3 || echo "NOVNC_CLONE_FAILED"
ln -sf /opt/noVNC/vnc.html /opt/noVNC/index.html 2>/dev/null || true
git clone -b v0.12.0 https://github.com/novnc/websockify.git /opt/noVNC/utils/websockify 2>&1 | tail -3 || echo "WEBSOCKIFY_CLONE_FAILED"

# --- pre-clone the coolton repo (public) so the agent can edit + PR immediately ---
mkdir -p /home/user/work
git clone __COOLTON_REPO__ /home/user/work/coolton; echo "CLONE_RC=$?"
sudo chown -R user:user /home/user/work 2>/dev/null || true
cd /home/user/work/coolton 2>/dev/null || true
git remote set-url origin __COOLTON_REPO__ 2>/dev/null || true
python3 -m venv .venv 2>/dev/null || true
if [ -f requirements.txt ] && [ -x ./.venv/bin/pip ]; then ./.venv/bin/pip install -q -r requirements.txt 2>/dev/null || true; fi

echo "provision done: $(git --version) | $(gh --version 2>/dev/null | head -1) | node $(node --version 2>&1) | npm $(npm --version 2>&1) | bun $(bun --version 2>&1) | python3 $(python3 --version 2>&1) | uv $(uv --version 2>&1) | yt-dlp $(yt-dlp --version 2>&1)"
true
""".replace("__COOLTON_REPO__", COOLTON_REPO)

template = (
    Template()
    .from_debian_image("stable")  # debian:stable == trixie (Debian 13)
    .set_envs({"COOLTON_GH_USER": "coolton-agent"})
    .run_cmd(PROVISION)
)


def _log(entry):
    try:
        msg = entry.message
    except Exception:
        msg = str(entry)
    print(msg, flush=True)


if __name__ == "__main__":
    if not os.environ.get("E2B_API_KEY"):
        print("E2B_API_KEY not set", file=sys.stderr)
        sys.exit(1)
    print(f"Building template '{TEMPLATE_NAME}' on Debian 13 (trixie/stable)...")
    import traceback
    try:
        info = Template.build(template, TEMPLATE_NAME, skip_cache=True, on_build_logs=_log)
    except Exception:
        traceback.print_exc()
        sys.exit(1)
    print("\n=== BUILD COMPLETE ===")
    print("template_id:", info.template_id)
    # Persist the ID for agent.py to pick up.
    with open(os.path.join(os.path.dirname(__file__), "SANDBOX_TEMPLATE_ID"), "w") as f:
        f.write(info.template_id)
    print("written to SANDBOX_TEMPLATE_ID")
