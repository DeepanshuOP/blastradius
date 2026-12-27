#!/bin/sh
# Finds a Python and runs plugin.py with it: 3.11 or newer if there is one, else 3.9 or 3.10.
#   run.sh start | stop            from the hooks, with Claude Code's JSON on stdin
#   run.sh check DATA [options]    from /blastradius:check; DATA is the plugin's own data folder
here=$(dirname "$0")
[ "$1" = check ] && CLAUDE_PLUGIN_DATA=$2 && export CLAUDE_PLUGIN_DATA
notes="$CLAUDE_PLUGIN_DATA/sessions/$CLAUDE_CODE_SESSION_ID"
# The start is saved once per session. When it is resumed or compacted, this ends here, before any Python starts.
[ "$1" = start ] && [ -f "$notes.json" ] && exit 0

good() { [ -n "$1" ] && "$1" -I -c "import sys; sys.exit(sys.version_info < (3, $2))" >/dev/null 2>&1; }
for oldest in 11 9; do
    for python in python3 python3.14 python3.13 python3.12 python3.11 python3.10 python3.9 /opt/homebrew/bin/python3 /usr/local/bin/python3; do
        good "$python" $oldest && exec "$python" -I "$here/plugin.py" "$@"
    done
    python=$(uv python find --no-project ">=3.$oldest" 2>/dev/null || "$HOME/.local/bin/uv" python find --no-project ">=3.$oldest" 2>/dev/null)
    good "$python" $oldest && exec "$python" -I "$here/plugin.py" "$@"
done

why="BlastRadius: COULD NOT CHECK. It needs Python 3.9 or newer, and there is none on this computer. Nothing Claude changes is being checked."
if [ "$1" = check ]; then
    echo "$why"
elif [ "$1" = stop ] && [ ! -f "$notes.no-python" ]; then
    mkdir -p "$CLAUDE_PLUGIN_DATA/sessions" && : >"$notes.no-python"
    printf '{"systemMessage": "%s"}\n' "$why"
fi
exit 0
