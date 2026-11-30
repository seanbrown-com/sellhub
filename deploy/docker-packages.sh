# Optional guest package setup for Debian and Ubuntu. Sourced by install.sh.
as_root() {
    if [ "$(id -u)" -eq 0 ]; then
        "$@"
    else
        command -v sudo >/dev/null 2>&1 || fail "Run the guest package setup as root or with sudo."
        sudo "$@"
    fi
}

install_guest_packages() (
    need_engine=$1
    [ -r /etc/os-release ] || fail "Install the prerequisites for this guest's Linux distribution."
    . /etc/os-release
    case ${ID:-} in
        debian|ubuntu) ;;
        *) fail "Automatic package installation supports Debian and Ubuntu guests." ;;
    esac
    as_root apt-get update
    as_root apt-get install -y ca-certificates curl openssl
    if [ "$need_engine" -eq 0 ]; then
        return 0
    fi
    if [ ! -e /etc/apt/sources.list.d/docker.sources ] && [ ! -e /etc/apt/sources.list.d/docker.list ]; then
        codename=${UBUNTU_CODENAME:-${VERSION_CODENAME:-}}
        [ -n "$codename" ] || fail "Could not determine the distribution release for Docker packages."
        scratch=$(mktemp -d)
        trap 'rm -rf -- "$scratch"' EXIT
        trap 'exit 1' HUP INT TERM
        curl -fsSL "https://download.docker.com/linux/$ID/gpg" > "$scratch/docker.asc"
        as_root install -m 0755 -d /etc/apt/keyrings
        as_root install -m 0644 "$scratch/docker.asc" /etc/apt/keyrings/docker.asc
        cat > "$scratch/docker.sources" <<REPO
Types: deb
URIs: https://download.docker.com/linux/$ID
Suites: $codename
Components: stable
Architectures: $(dpkg --print-architecture)
Signed-By: /etc/apt/keyrings/docker.asc
REPO
        as_root install -m 0644 "$scratch/docker.sources" /etc/apt/sources.list.d/docker.sources
        as_root apt-get update
    fi
    as_root apt-get install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
    as_root systemctl enable --now docker
)
