//! Обход и удаление через дескрипторы каталогов: без symlink, чужих файлов и других томов.

use std::collections::HashSet;
use std::ffi::{CStr, CString};
use std::io;
use std::os::fd::{AsFd, BorrowedFd, OwnedFd};
use std::path::Path;
use std::time::{Duration, SystemTime};

use rustix::fs::{AtFlags, Dir, FileType, Mode, OFlags, Stat};

use crate::processes::{self, Inode};
use crate::target::LOCKS;

pub const TRASH_PREFIX: &[u8] = b".rust-cache-prune-trash-";

const DIR_FLAGS: OFlags = OFlags::RDONLY
    .union(OFlags::DIRECTORY)
    .union(OFlags::NOFOLLOW)
    .union(OFlags::CLOEXEC);

#[allow(clippy::unnecessary_cast)]
pub fn inode(info: &Stat) -> Inode {
    (info.st_dev as u64, info.st_ino as u64)
}

pub fn is_dir(info: &Stat) -> bool {
    FileType::from_raw_mode(info.st_mode) == FileType::Directory
}

fn is_mine(info: &Stat) -> bool {
    info.st_uid == rustix::process::getuid().as_raw()
}

#[allow(clippy::unnecessary_cast)]
fn allocated(info: &Stat) -> u64 {
    info.st_blocks as u64 * 512
}

#[allow(clippy::unnecessary_cast)]
fn modified(info: &Stat) -> SystemTime {
    SystemTime::UNIX_EPOCH + Duration::from_secs((info.st_mtime as i64).max(0) as u64)
}

fn checked(fd: OwnedFd) -> io::Result<OwnedFd> {
    if is_mine(&rustix::fs::fstat(&fd)?) {
        Ok(fd)
    } else {
        Err(io::Error::new(
            io::ErrorKind::PermissionDenied,
            "каталог принадлежит другому пользователю",
        ))
    }
}

pub fn open_dir(path: &Path) -> io::Result<OwnedFd> {
    checked(rustix::fs::open(path, DIR_FLAGS, Mode::empty())?)
}

pub fn open_dir_at(parent: BorrowedFd, name: &CStr) -> io::Result<OwnedFd> {
    checked(rustix::fs::openat(parent, name, DIR_FLAGS, Mode::empty())?)
}

pub fn stat_at(parent: BorrowedFd, name: &CStr) -> io::Result<Stat> {
    Ok(rustix::fs::statat(parent, name, AtFlags::SYMLINK_NOFOLLOW)?)
}

pub fn names(dir: BorrowedFd) -> io::Result<Vec<CString>> {
    let mut names = Vec::new();
    for entry in Dir::read_from(dir)? {
        let entry = entry?;
        if !matches!(entry.file_name().to_bytes(), b"." | b"..") {
            names.push(entry.file_name().to_owned());
        }
    }
    names.sort();
    Ok(names)
}

pub struct Stats {
    pub bytes: u64,
    pub newest: SystemTime,
    pub trash: bool,
}

struct Scan {
    stats: Stats,
    device: u64,
    linked: HashSet<Inode>,
}

impl Scan {
    fn walk(&mut self, dir: BorrowedFd, in_trash: bool) -> io::Result<()> {
        for name in names(dir)? {
            let info = match stat_at(dir, &name) {
                Ok(info) => info,
                Err(error) if error.kind() == io::ErrorKind::NotFound => continue,
                Err(error) => return Err(error),
            };
            let trash = in_trash || name.to_bytes().starts_with(TRASH_PREFIX);
            self.stats.trash |= trash;
            // Cargo связывает deps/ и debug/ жёсткими ссылками: место считаем один раз.
            if is_dir(&info) || info.st_nlink <= 1 || self.linked.insert(inode(&info)) {
                self.stats.bytes += allocated(&info);
            }
            if is_dir(&info) {
                if is_mine(&info) && inode(&info).0 == self.device {
                    match open_dir_at(dir, &name) {
                        Ok(child) => self.walk(child.as_fd(), trash)?,
                        Err(error) if error.kind() == io::ErrorKind::NotFound => {}
                        Err(error) => return Err(error),
                    }
                }
            } else if !trash && !LOCKS.contains(&name.as_c_str()) {
                // Файл блокировки могли создать мы сами.
                self.stats.newest = self.stats.newest.max(modified(&info));
            }
        }
        Ok(())
    }
}

/// Любая ошибка чтения прерывает подсчёт: по неполным данным свежую сборку можно принять за старую.
pub fn stats(dir: BorrowedFd) -> io::Result<Stats> {
    let root = rustix::fs::fstat(dir)?;
    let mut scan = Scan {
        stats: Stats {
            bytes: 0,
            newest: SystemTime::UNIX_EPOCH,
            trash: false,
        },
        device: inode(&root).0,
        linked: HashSet::new(),
    };
    scan.walk(dir, false)?;
    if scan.stats.newest == SystemTime::UNIX_EPOCH {
        scan.stats.newest = modified(&root);
    }
    Ok(scan.stats)
}

pub struct Remover {
    pub freed: u64,
    pub errors: Vec<io::Error>,
    pub dry_run: bool,
    linked: HashSet<Inode>,
    counter: u32,
}

impl Remover {
    pub fn new(dry_run: bool) -> Self {
        Self {
            freed: 0,
            errors: Vec::new(),
            dry_run,
            linked: HashSet::new(),
            counter: 0,
        }
    }

    /// Сначала переименовываем: Cargo не увидит каталог, удалённый наполовину.
    pub fn remove(&mut self, parent: BorrowedFd, name: &CStr) {
        let result = self
            .isolate(parent, name)
            .and_then(|name| self.delete(parent, &name));
        if let Err(error) = result
            && error.kind() != io::ErrorKind::NotFound
        {
            self.errors.push(error);
        }
    }

    fn isolate(&mut self, parent: BorrowedFd, name: &CStr) -> io::Result<CString> {
        if self.dry_run
            || name.to_bytes().starts_with(TRASH_PREFIX)
            || !is_dir(&stat_at(parent, name)?)
        {
            return Ok(name.to_owned());
        }
        loop {
            self.counter += 1;
            let mut trash = TRASH_PREFIX.to_vec();
            trash.extend(format!("{}-{}", std::process::id(), self.counter).bytes());
            let trash = CString::new(trash).expect("имя без нулевых байтов");
            // Свободное имя обязательно: rename молча заменил бы пустой каталог.
            if stat_at(parent, &trash).is_err_and(|error| error.kind() == io::ErrorKind::NotFound) {
                rustix::fs::renameat(parent, name, parent, &trash)?;
                return Ok(trash);
            }
        }
    }

    fn delete(&mut self, parent: BorrowedFd, name: &CStr) -> io::Result<()> {
        let info = stat_at(parent, name)?;
        let device = inode(&rustix::fs::fstat(parent)?).0;
        if !is_mine(&info) || inode(&info).0 != device {
            return Err(io::Error::new(
                io::ErrorKind::PermissionDenied,
                format!("чужой файл или другой том: {}", name.to_string_lossy()),
            ));
        }
        let mut flags = AtFlags::empty();
        if is_dir(&info) {
            let child = open_dir_at(parent, name)?;
            if !self.dry_run && info.st_mode & 0o700 != 0o700 {
                rustix::fs::fchmod(&child, Mode::RWXU)?;
            }
            for entry in names(child.as_fd())? {
                match self.delete(child.as_fd(), &entry) {
                    Err(error) if error.kind() != io::ErrorKind::NotFound => return Err(error),
                    _ => {}
                }
            }
            flags = AtFlags::REMOVEDIR;
        }
        if !self.dry_run {
            rustix::fs::unlinkat(parent, name, flags)?;
        }
        // Место освобождает только последняя жёсткая ссылка; в dry-run ссылки не убывают.
        if is_dir(&info) || info.st_nlink <= 1 || self.dry_run && self.linked.insert(inode(&info)) {
            self.freed += allocated(&info);
        }
        Ok(())
    }
}

pub fn prune_cache(path: &Path, min_age: Duration, dry_run: bool) -> io::Result<u64> {
    let dir = open_dir(path)?;
    let stats = stats(dir.as_fd())?;
    let entries = names(dir.as_fd())?;
    let idle = stats.newest.elapsed().unwrap_or_default() >= min_age;
    if entries.is_empty() || !idle || processes::running()?.rust_tool {
        return Ok(0);
    }
    let mut remover = Remover::new(dry_run);
    for name in entries {
        remover.remove(dir.as_fd(), &name);
    }
    match remover.errors.pop() {
        Some(error) => Err(error),
        None => Ok(remover.freed),
    }
}
