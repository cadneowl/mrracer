#!/bin/sh
# Nightly: bring the repositories skills read (~/repos/*) up to date with their branch.
# GitLab auth comes from GITLAB_TOKEN (EnvironmentFile) through the git credential helper
# set up for gitlab.example.com — no token is written into any .git/config.
# A repo whose working tree someone changed by hand is left alone.
for r in "$HOME"/repos/*/; do
  name=$(basename "$r")
  if [ -n "$(git -C "$r" status --porcelain --untracked-files=no)" ]; then
    echo "$name: local changes, skipped"; continue
  fi
  b=$(git -C "$r" rev-parse --abbrev-ref HEAD)
  git -C "$r" fetch -q origin "$b" && git -C "$r" reset -q --hard FETCH_HEAD
  echo "$name: $(git -C "$r" log -1 --format='%h %cs')"
done
