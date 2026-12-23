//! Один каталог target: проверка, блокировки Cargo и очистка.

use std::ffi::{CStr, CString};
use std::io::{self, Read};
use std::os::fd::{AsFd, BorrowedFd, OwnedFd};
use std::path::Path;
use std::time::Duration;

use rustix::fs::{FileType, FlockOperation, Mode, OFlags};

use crate::processes;
use crate::tree::{self, Remover, Stats, TRASH_PREFIX};

pub const LOCKS: &[&CStr] = &[
    c".cargo-lock",
    c".cargo-build-lock",
    c".cargo-artifact-lock",
];
const TAG_SIGNATURE: &[u8] = b"Signature: 8a477f597d28d172789f06886806bc55";
/// Что Cargo сам кладёт в корень target помимо каталогов профилей.
const ROOT_ENTRIES: &[&[u8]] = &[
    b"doc",
    b"package",
    b"tmp",
    b".rustc_info.json",
    b".rustdoc_fingerprint.json",
    b".future-incompat-report.json",
];

pub enum Outcome {
    Pruned { freed: u64, errors: Vec<io::Error> },
    Skipped(&'static str),
}

pub struct Target {
    dir: OwnedFd,
}

struct Profile {
    dir: OwnedFd,
    /// Удерживаются до конца очистки.
    _locks: Vec<OwnedFd>,
}

fn is_kind(dir: BorrowedFd, name: &CStr, kind: FileType) -> bool {
    tree::stat_at(dir, name).is_ok_and(|info| FileType::from_raw_mode(info.st_mode) == kind)
}

fn is_profile(dir: BorrowedFd) -> bool {
    let has_dir = |name| is_kind(dir, name, FileType::Directory);
    LOCKS
        .iter()
        .any(|lock| is_kind(dir, lock, FileType::RegularFile))
        || has_dir(c".fingerprint") && has_dir(c"deps")
}

fn has_cargo_tag(dir: BorrowedFd) -> bool {
    let flags = OFlags::RDONLY | OFlags::NOFOLLOW | OFlags::NONBLOCK | OFlags::CLOEXEC;
    let Ok(file) = rustix::fs::openat(dir, c"CACHEDIR.TAG", flags, Mode::empty()) else {
        return false;
    };
    let mut head = Vec::new();
    std::fs::File::from(file)
        .take(256)
        .read_to_end(&mut head)
        .is_ok()
        && head.starts_with(TAG_SIGNATURE)
        && String::from_utf8_lossy(&head)
            .to_lowercase()
            .contains("created by cargo")
}

fn subdirectories(dir: BorrowedFd) -> io::Result<Vec<(CString, OwnedFd)>> {
    let mut found = Vec::new();
    for name in tree::names(dir)? {
        if name.to_bytes().starts_with(b".") || ROOT_ENTRIES.contains(&name.to_bytes()) {
            continue;
        }
        if tree::is_dir(&tree::stat_at(dir, &name)?) {
            found.push((name.clone(), tree::open_dir_at(dir, &name)?));
        }
    }
    Ok(found)
}

impl Target {
    /// `InvalidData`, если это не каталог Cargo.
    pub fn open(path: &Path) -> io::Result<Self> {
        let dir = tree::open_dir(path)?;
        let fd = dir.as_fd();
        let source =
            is_kind(fd, c"Cargo.toml", FileType::RegularFile) || tree::stat_at(fd, c".git").is_ok();
        if source || !(has_cargo_tag(fd) || is_kind(fd, c".rustc_info.json", FileType::RegularFile))
        {
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                "не каталог Cargo target",
            ));
        }
        Ok(Self { dir })
    }

    pub fn stats(&self) -> io::Result<Stats> {
        tree::stats(self.dir.as_fd())
    }

    /// `target/<профиль>` и `target/<платформа>/<профиль>`.
    fn profiles(&self) -> io::Result<Vec<OwnedFd>> {
        let mut profiles = Vec::new();
        for (name, dir) in subdirectories(self.dir.as_fd())? {
            if is_profile(dir.as_fd()) {
                profiles.push(dir);
            } else if name.to_bytes().contains(&b'-') {
                let nested = subdirectories(dir.as_fd())?;
                profiles.extend(
                    nested
                        .into_iter()
                        .map(|(_, dir)| dir)
                        .filter(|dir| is_profile(dir.as_fd())),
                );
            }
        }
        Ok(profiles)
    }

    fn in_use(&self) -> io::Result<bool> {
        let info = rustix::fs::fstat(&self.dir)?;
        Ok(processes::running()?
            .directories
            .contains(&tree::inode(&info)))
    }

    pub fn prune(&self, min_age: Duration, dry_run: bool) -> io::Result<Outcome> {
        if self.in_use()? {
            return Ok(Outcome::Skipped("из него запущен процесс"));
        }
        let mut profiles = Vec::new();
        for dir in self.profiles()? {
            match lock(dir.as_fd(), dry_run)? {
                Some(locks) => profiles.push(Profile { dir, _locks: locks }),
                None => return Ok(Outcome::Skipped("идёт сборка")),
            }
        }

        let mut remover = Remover::new(dry_run);
        let roots = || {
            profiles
                .iter()
                .map(|profile| profile.dir.as_fd())
                .chain([self.dir.as_fd()])
        };
        for dir in roots() {
            for name in tree::names(dir)? {
                if name.to_bytes().starts_with(TRASH_PREFIX) {
                    remover.remove(dir, &name);
                }
            }
        }

        // Под блокировками проверяем заново: до них проект могли собрать или запустить.
        let fresh = self.stats()?.newest.elapsed().unwrap_or_default() < min_age;
        if !fresh && !self.in_use()? {
            for profile in &profiles {
                for name in tree::names(profile.dir.as_fd())? {
                    // Файлы блокировок остаются: на них уже может ждать другой cargo.
                    if !LOCKS.contains(&name.as_c_str()) {
                        remover.remove(profile.dir.as_fd(), &name);
                    }
                }
            }
            for name in tree::names(self.dir.as_fd())? {
                if ROOT_ENTRIES.contains(&name.to_bytes()) {
                    remover.remove(self.dir.as_fd(), &name);
                }
            }
        }
        Ok(Outcome::Pruned {
            freed: remover.freed,
            errors: remover.errors,
        })
    }
}

/// `None`, если профиль занят.
fn lock(profile: BorrowedFd, dry_run: bool) -> io::Result<Option<Vec<OwnedFd>>> {
    let mut held = Vec::new();
    for name in LOCKS {
        let mut flags = OFlags::RDWR | OFlags::NOFOLLOW | OFlags::CLOEXEC;
        // Старая раскладка без файла: создаём, чтобы новый cargo дождался конца очистки.
        if *name == c".cargo-lock" && !dry_run {
            flags |= OFlags::CREATE;
        }
        let file = match rustix::fs::openat(profile, *name, flags, Mode::from_raw_mode(0o644)) {
            Ok(file) => file,
            Err(rustix::io::Errno::NOENT) => continue,
            Err(error) => return Err(error.into()),
        };
        match rustix::fs::flock(&file, FlockOperation::NonBlockingLockExclusive) {
            Ok(()) => held.push(file),
            Err(rustix::io::Errno::WOULDBLOCK) => return Ok(None),
            Err(error) => return Err(error.into()),
        }
    }
    Ok(Some(held))
}
