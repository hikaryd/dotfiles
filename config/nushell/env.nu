$env.PATH = ($env.PATH | prepend ($nu.home-dir | path join ".local/bin") | uniq)
if ($env.UV_CACHE_DIR? | default "" | is-empty) {
  $env.UV_CACHE_DIR = ($nu.home-dir | path join ".cache" "uv")
}
