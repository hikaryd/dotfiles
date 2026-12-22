# Аргументы идут отдельными argv; приватные определения остаются в private.zsh.
def --wrapped claude [...args: string] {
  let aclaude = ($nu.home-dir | path join ".local/bin/aclaude")
  if ($aclaude | path exists) {
    ^$aclaude ...$args
  } else {
    ^($nu.home-dir | path join ".local/bin/claude") ...$args
  }
}
def --wrapped agy [...args: string] {
  ^/bin/zsh -c 'agy "$@"' agy ...$args
}
def --wrapped agy-api [...args: string] {
  ^/bin/zsh -c 'agy-api "$@"' agy-api ...$args
}
alias zs = ^($env.DOTS_ROOT | path join "scripts/dots-zsh") --run

# Только навигация: TUI получает настоящий терминал, не буферизированный pipeline.
def --env --wrapped dots-cd [name: string, ...args: string] {
  let target = (^mktemp -t dots-nu-cwd | str trim)
  try {
    let code = try {
      ^($env.DOTS_ROOT | path join "scripts/dots-zsh") --cwd-file $target --run $name ...$args
      $env.LAST_EXIT_CODE
    } catch { $env.LAST_EXIT_CODE? | default 1 }
    let directory = (open --raw $target)
    rm $target
    if ($directory | is-not-empty) { cd $"($directory)/." }
    $env.LAST_EXIT_CODE = $code
    if $code != 0 { ^/bin/sh -c 'exit "$1"' -- ($code | into string) }
  } catch {|err|
    rm -f $target
    error make $err
  }
}
def --env --wrapped z [...args: string] { dots-cd z ...$args }
def --env --wrapped zi [...args: string] { dots-cd zi ...$args }
def --env --wrapped y [...args: string] { dots-cd y ...$args }
def --env --wrapped tp [...args: string] { dots-cd tp ...$args }
