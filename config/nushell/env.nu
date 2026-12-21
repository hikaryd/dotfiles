if ($env.UV_CACHE_DIR? | default "" | is-empty) {
  $env.UV_CACHE_DIR = ($nu.home-dir | path join ".cache" "uv")
}

# libgit2 (gitui) ignores IdentityAgent in ~/.ssh/config and reads only SSH_AUTH_SOCK.
let onepass_sock = ($nu.home-dir | path join "Library" "Group Containers" "2BUA8C4S2C.com.1password" "t" "agent.sock")
let current_sock = ($env.SSH_AUTH_SOCK? | default "")
if ($onepass_sock | path exists) and (
  ($current_sock | is-empty)
  or ($current_sock | str starts-with "/var/run/com.apple.launchd.")
  or ($current_sock | str starts-with "/private/var/run/com.apple.launchd.")
  or ($current_sock | str starts-with "/tmp/com.apple.launchd.")
  or ($current_sock | str starts-with "/private/tmp/com.apple.launchd.")
) {
  $env.SSH_AUTH_SOCK = $onepass_sock
}
