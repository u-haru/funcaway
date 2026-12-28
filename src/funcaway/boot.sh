# The first thing to run on the server, with whatever sh it has: find uv and a Python, and run agent.py with it.
# server.py puts a line with the arguments in front of this file.

task=$1        # "receive": store the uv that comes through stdin
               # "ask": look at or stop what is there; "work": anything else
tmp=$2         # the directory for all our files
uv=$3          # path of the uv to use, "bundled" for our own, or empty for any
uv_version=$4  # of our own
agent=$5       # the text of agent.py
request=$6     # for agent.py

fail() {
    echo "funcaway: $1" >&2
    exit 1
}

home_path() {  # replaces ~/, which sh does not do in arguments
    case $1 in
        \~/*) printf '%s\n' "$HOME/${1#??}" ;;
        *) printf '%s\n' "$1" ;;
    esac
}

find_python() {
    "$uv" python find --system '>=3.11' 2>/dev/null </dev/null
}

base=$(home_path "$tmp")/funcaway-$(id -u)
(umask 077; mkdir -p "$base/bin") || exit 1
# /tmp is shared: refuse a directory that someone else prepared under our name.
# shellcheck disable=SC3067  # not POSIX, but dash, bash, busybox, ksh and zsh have -O
if [ ! -O "$base" ] || [ -L "$base" ]; then
    fail "$base belongs to another user"
fi
own_uv=$base/bin/uv-$uv_version

if [ "$task" = receive ]; then
    new=$own_uv.$$
    cat > "$new" && chmod 755 "$new" || exit 1
    if ! "$new" --version >/dev/null; then
        rm -f "$new"
        fail "cannot run programs in $base; choose another directory with tmp="
    fi
    mv "$new" "$own_uv"
    exit
fi

case $uv in
    bundled) uv=$own_uv ;;
    "")
        uv=$own_uv
        [ -x "$uv" ] || uv=$(command -v uv) || uv=$HOME/.local/bin/uv
        ;;
    *)
        uv=$(home_path "$uv")
        [ -x "$uv" ] || fail "no uv at $uv"
        ;;
esac

# Finding Python takes a moment, so remember it.
python=$(cat "$base/bin/python" 2>/dev/null)
if [ ! -x "$python" ]; then
    if [ ! -x "$uv" ]; then
        [ "$task" = ask ] && exit  # nothing of ours can be running
        echo
        echo "FUNCAWAY need uv $(uname -m)"
        exit
    fi
    if ! python=$(find_python); then
        [ "$task" = ask ] && exit
        "$uv" python install -q 3.13 >&2 </dev/null || exit 1
        python=$(find_python) || fail "uv installed Python, but cannot find it"
    fi
    echo "$python" > "$base/bin/python"
fi

exec "$python" -ISc "$agent" "$base" "$uv" "$request"
