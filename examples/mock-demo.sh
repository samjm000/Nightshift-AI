#!/bin/sh
set -eu

mode=${1:-}
if [ "$#" -gt 1 ] || { [ -n "$mode" ] && [ "$mode" != "--gui" ]; }; then
    printf 'Usage: %s [--gui]\n' "$0" >&2
    exit 2
fi

demo_dir=$(mktemp -d)
repo="$demo_dir/project"
export NIGHTSHIFT_HOME="$demo_dir/data"

git init -q -b main "$repo"
git -C "$repo" -c user.name="NightShift Demo" -c user.email="demo@example.invalid" commit -q --allow-empty -m "Initial commit"
git -C "$repo" config user.name "NightShift Demo"
git -C "$repo" config user.email "demo@example.invalid"

nightshift init
nightshift project add "$repo"
if [ "$mode" = "--gui" ]; then
    nightshift task add "Try the NightShift desktop" \
        --step "Write the demo notes" \
        --step "Add a second checklist item"
    printf 'Demo files remain in %s\n' "$demo_dir"
    exec nightshift gui
fi

task_id=$(nightshift task add "Run a disposable mock task")
nightshift run --once
nightshift task show "$task_id"
nightshift report
printf 'Demo files remain in %s\n' "$demo_dir"
