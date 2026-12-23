mod processes;
mod target;
mod tree;

use std::ffi::{CStr, OsStr, OsString};
use std::io;
use std::os::unix::ffi::OsStrExt;
use std::path::{Path, PathBuf};
use std::process::ExitCode;
use std::time::{Duration, SystemTime};

use target::{Outcome, Target};

const USAGE: &str = "\
rust-cache-prune: чистит target/ проектов Rust, удаляя только созданное Cargo.

  --dry-run             показать, что будет удалено
  --root DIR            где искать проекты (~/Documents/dev)
  --idle-hours N        очистить target без новых сборок N часов (168)
  --keep-hours N        лимит не трогает target, собранный за последние N часов (12)
  --total-maxsize SIZE  общий лимит на все target, например 12GB; 0B отключает (12GB)";

const MAX_DEPTH: usize = 5;
const SKIP_DIRS: &[&str] = &[
    "node_modules",
    "venv",
    "target",
    "__pycache__",
    "dist",
    "build",
];
// Меньше этого остаются только файлы блокировок и метки: чистить нечего.
const NEGLIGIBLE: u64 = 1 << 20;

struct Options {
    dry_run: bool,
    root: PathBuf,
    idle: Duration,
    keep: Duration,
    total: u64,
}

fn login_home() -> io::Result<PathBuf> {
    // HOME подменяют изолированные профили (agy-profile), поэтому домашний каталог берём из passwd.
    let record = unsafe { libc::getpwuid(libc::getuid()) };
    if record.is_null() {
        return Err(io::Error::other("нет записи пользователя в passwd"));
    }
    let dir = unsafe { CStr::from_ptr((*record).pw_dir) };
    let home = PathBuf::from(OsStr::from_bytes(dir.to_bytes()));
    if home.is_absolute() {
        Ok(home)
    } else {
        Err(io::Error::other("домашний каталог в passwd не абсолютный"))
    }
}

fn parse_size(text: &str) -> Option<u64> {
    let text = text.trim();
    let split = text.find(|c: char| c.is_ascii_alphabetic())?;
    let number: f64 = text[..split].trim().parse().ok()?;
    let unit: u64 = match text[split..].to_ascii_lowercase().as_str() {
        "b" => 1,
        "kb" => 1000,
        "mb" => 1000_u64.pow(2),
        "gb" => 1000_u64.pow(3),
        "tb" => 1000_u64.pow(4),
        "kib" => 1 << 10,
        "mib" => 1 << 20,
        "gib" => 1 << 30,
        "tib" => 1 << 40,
        _ => return None,
    };
    (number.is_finite() && number >= 0.0).then_some((number * unit as f64) as u64)
}

fn parse_hours(text: &str) -> Option<Duration> {
    let hours: f64 = text.parse().ok()?;
    // Ноль означал бы «удалить всё только что собранное».
    (hours > 0.0).then(|| Duration::try_from_secs_f64(hours * 3600.0).ok())?
}

fn parse_options(home: &Path) -> Result<Option<Options>, String> {
    let mut options = Options {
        dry_run: false,
        root: home.join("Documents/dev"),
        idle: Duration::from_secs(168 * 3600),
        keep: Duration::from_secs(12 * 3600),
        total: 12_000_000_000,
    };
    let mut args = std::env::args_os().skip(1);
    while let Some(arg) = args.next() {
        let name = arg.to_string_lossy().into_owned();
        let mut value = || -> Result<OsString, String> {
            args.next()
                .ok_or_else(|| format!("{name} требует значение"))
        };
        let invalid = |value: &OsStr| format!("{name}: неверное значение {}", value.display());
        match name.as_str() {
            "--dry-run" => options.dry_run = true,
            "-h" | "--help" => return Ok(None),
            "--root" => options.root = PathBuf::from(value()?),
            "--idle-hours" | "--keep-hours" => {
                let raw = value()?;
                let hours = raw
                    .to_str()
                    .and_then(parse_hours)
                    .ok_or_else(|| invalid(&raw))?;
                if name == "--idle-hours" {
                    options.idle = hours;
                } else {
                    options.keep = hours;
                }
            }
            "--total-maxsize" => {
                let raw = value()?;
                options.total = raw
                    .to_str()
                    .and_then(parse_size)
                    .ok_or_else(|| invalid(&raw))?;
            }
            _ => return Err(format!("неизвестный аргумент {name}")),
        }
    }
    Ok(Some(options))
}

/// Каталоги `target` рядом с `Cargo.toml`. По symlink не ходим.
fn discover(dir: &Path, depth: usize, found: &mut Vec<PathBuf>, errors: &mut usize) {
    let entries = match std::fs::read_dir(dir) {
        Ok(entries) => entries,
        Err(error) if error.kind() == io::ErrorKind::NotFound && depth > 0 => return,
        Err(error) => {
            eprintln!("rust-cache-prune: не прочитать {}: {error}", dir.display());
            *errors += 1;
            return;
        }
    };
    let (mut manifest, mut target, mut children) = (false, false, Vec::new());
    for entry in entries.flatten() {
        let Ok(kind) = entry.file_type() else {
            continue;
        };
        let name = entry.file_name();
        match name.to_str() {
            Some("Cargo.toml") => manifest = kind.is_file(),
            Some("target") => target = kind.is_dir(),
            Some(text) if SKIP_DIRS.contains(&text) => {}
            _ if name.as_bytes().starts_with(b".") && name != ".worktrees" => {}
            _ if kind.is_dir() => children.push(entry.path()),
            _ => {}
        }
    }
    if manifest && target {
        found.push(dir.join("target"));
    }
    if depth < MAX_DEPTH {
        children.sort();
        for child in children {
            discover(&child, depth + 1, found, errors);
        }
    }
}

/// SDK от cargo-xwin встроенная очистка Cargo не видит.
fn xwin_caches(home: &Path) -> Vec<PathBuf> {
    let suffix = "Library/Caches/cargo-xwin";
    let mut caches = vec![home.join(suffix)];
    if let Ok(profiles) = std::fs::read_dir(home.join(".local/share/agy-profiles")) {
        caches.extend(
            profiles
                .flatten()
                .map(|profile| profile.path().join(suffix)),
        );
    }
    // agy-profile делает кэши профиля симлинками на настоящие.
    caches.retain(|path| {
        path.is_dir()
            && match (path.canonicalize(), home.canonicalize()) {
                (Ok(real), Ok(real_home)) => path
                    .strip_prefix(home)
                    .is_ok_and(|rel| real == real_home.join(rel)),
                _ => false,
            }
    });
    caches
}

fn human(bytes: u64) -> String {
    match bytes {
        b if b >= 1 << 30 => format!("{:.2} GiB", b as f64 / (1_u64 << 30) as f64),
        b if b >= 1 << 20 => format!("{:.1} MiB", b as f64 / (1_u64 << 20) as f64),
        b => format!("{} KiB", b >> 10),
    }
}

fn age(newest: SystemTime) -> Duration {
    // Время из будущего считаем свежим.
    newest.elapsed().unwrap_or_default()
}

struct Pruner {
    dry_run: bool,
    failed: bool,
}

impl Pruner {
    fn fail(&mut self, path: &Path, error: &io::Error) {
        eprintln!("rust-cache-prune: {}: {error}", path.display());
        self.failed = true;
    }

    /// Возвращает освобождённый объём.
    fn prune(&mut self, path: &Path, min_age: Duration, reason: &str) -> u64 {
        let outcome = Target::open(path).and_then(|target| target.prune(min_age, self.dry_run));
        match outcome {
            Ok(Outcome::Pruned { freed, errors }) => {
                for error in errors {
                    eprintln!("rust-cache-prune: {}: {error}", path.display());
                    self.failed = true;
                }
                if freed > 0 {
                    let verb = if self.dry_run {
                        "будет очищен"
                    } else {
                        "очищен"
                    };
                    println!(
                        "rust-cache-prune: {verb} {} ({}, {reason})",
                        path.display(),
                        human(freed)
                    );
                }
                freed
            }
            Ok(Outcome::Skipped(why)) => {
                println!("rust-cache-prune: пропуск {} ({why})", path.display());
                0
            }
            Err(error) if error.kind() == io::ErrorKind::NotFound => 0,
            Err(error) => {
                self.fail(path, &error);
                0
            }
        }
    }
}

fn run(home: &Path, options: &Options) -> bool {
    let mut pruner = Pruner {
        dry_run: options.dry_run,
        failed: false,
    };
    let (mut targets, mut scan_errors) = (Vec::new(), 0);
    if options.root.symlink_metadata().is_ok() {
        discover(&options.root, 0, &mut targets, &mut scan_errors);
    }
    pruner.failed = scan_errors > 0;

    let mut remaining = Vec::new();
    for path in targets {
        let stats = match Target::open(&path) {
            Ok(target) => match target.stats() {
                Ok(stats) => stats,
                Err(error) => {
                    pruner.fail(&path, &error);
                    continue;
                }
            },
            // Каталог не похож на Cargo target: чужое не трогаем и не шумим.
            Err(error)
                if matches!(
                    error.kind(),
                    io::ErrorKind::InvalidData | io::ErrorKind::NotFound
                ) =>
            {
                continue;
            }
            Err(error) => {
                pruner.fail(&path, &error);
                continue;
            }
        };
        if stats.bytes < NEGLIGIBLE && !stats.trash {
            continue;
        }
        let mut left = stats.bytes;
        if stats.trash || age(stats.newest) >= options.idle {
            left = left.saturating_sub(pruner.prune(&path, options.idle, "давно не собирался"));
        }
        remaining.push((stats.newest, left, path));
    }

    let mut total: u64 = remaining.iter().map(|(_, bytes, _)| bytes).sum();
    if options.total > 0 && total > options.total {
        remaining.sort();
        for (newest, bytes, path) in &remaining {
            if total <= options.total || age(*newest) < options.keep {
                break;
            }
            if *bytes >= NEGLIGIBLE {
                total = total.saturating_sub(pruner.prune(path, options.keep, "общий лимит"));
            }
        }
        if total > options.total {
            println!(
                "rust-cache-prune: осталось {} при лимите {}: остальное недавно собрано или занято",
                human(total),
                human(options.total)
            );
        }
    }

    for cache in xwin_caches(home) {
        match tree::prune_cache(&cache, options.idle, options.dry_run) {
            Ok(0) => {}
            Ok(freed) => println!(
                "rust-cache-prune: кэш {} ({})",
                cache.display(),
                human(freed)
            ),
            Err(error) => pruner.fail(&cache, &error),
        }
    }
    !pruner.failed
}

fn main() -> ExitCode {
    let home = match login_home() {
        Ok(home) => home,
        Err(error) => {
            eprintln!("rust-cache-prune: {error}");
            return ExitCode::FAILURE;
        }
    };
    match parse_options(&home) {
        Ok(Some(options)) if run(&home, &options) => ExitCode::SUCCESS,
        Ok(Some(_)) => ExitCode::FAILURE,
        Ok(None) => {
            println!("{USAGE}");
            ExitCode::SUCCESS
        }
        Err(message) => {
            eprintln!("rust-cache-prune: {message}\n\n{USAGE}");
            ExitCode::from(2)
        }
    }
}
