#!/usr/bin/env bash
# Fresh-project guard used before any restore container is created.

project_is_fresh() {
  local project="$1" value
  if ! value=$(docker ps -aq --filter "label=com.docker.compose.project=$project" 2>/dev/null); then
    return 2
  fi
  if [ -n "$value" ]; then
    return 1
  fi
  if ! value=$(docker network ls -q --filter "name=^${project}_default$" 2>/dev/null); then
    return 2
  fi
  if [ -n "$value" ]; then
    return 1
  fi
  if ! value=$(docker volume ls -q 2>/dev/null); then
    return 2
  fi
  if printf '%s\n' "$value" | grep -Eq "^${project}(_|$)"; then
    return 1
  fi
  return 0
}
