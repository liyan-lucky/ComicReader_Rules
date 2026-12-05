#!/usr/bin/env bash
set -euo pipefail

image=ghcr.io/liyan-lucky/searxng_diy@sha256:98f2cefeb3d73aea52e6eacf90e60f30a28c36619d9f9392a6a54efb4afabd50
if timeout 90s docker pull "$image" &&
   docker run -d --name catalog-diy-search -p 127.0.0.1:8080:8080 "$image"; then
  for i in {1..15}; do
    if config=$(curl --fail --silent --max-time 2 http://127.0.0.1:8080/config) &&
       web_engines=$(jq -er '
         [.engines[].name] as $available |
         (if ($available | index("dongman comics") != null and index("tencent comics") != null) then
           ["google","bing","duckduckgo","brave","qwant","startpage","mojeek","baidu"] |
           map(. as $engine | select($available | index($engine) != null)) | join(",")
         else empty end)
       ' <<< "$config"); then
      {
        echo 'DIY_SEARCH_URL=http://127.0.0.1:8080/search'
        printf 'DIY_WEB_ENGINES=%s\n' "$web_engines"
      } >> "$GITHUB_ENV"
      if [[ -z "$web_engines" ]]; then
        echo '::warning::SearXNG started without any registered web engines.'
      else
        printf '[diy-search] Registered web engines: %s\n' "$web_engines"
      fi
      exit 0
    fi
    sleep 2
  done
  docker logs catalog-diy-search 2>&1 | tail -n 20 || true
fi
echo '::warning::SearXNG DIY unavailable; continuing with the web search providers.'
