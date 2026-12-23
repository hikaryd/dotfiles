//! Исполняемые файлы запущенных процессов: из занятого target ничего не удаляем.

use std::collections::HashSet;
use std::io;
use std::os::unix::fs::MetadataExt;
use std::path::PathBuf;

pub type Inode = (u64, u64);

const RUST_TOOLS: &[&str] = &[
    "cargo",
    "cargo-clippy",
    "cargo-xwin",
    "clippy-driver",
    "rust-analyzer",
    "rustc",
    "rustdoc",
];

pub struct Running {
    /// Каталоги, внутри которых лежит запущенный файл.
    pub directories: HashSet<Inode>,
    pub rust_tool: bool,
}

pub fn running() -> io::Result<Running> {
    let mut state = Running {
        directories: HashSet::new(),
        rust_tool: false,
    };
    let executables = executables()?;
    // Как минимум мы сами: пустой список означает, что опрос не сработал.
    if executables.is_empty() {
        return Err(io::Error::other("не удалось получить список процессов"));
    }
    for path in executables {
        let name = path
            .file_name()
            .unwrap_or_default()
            .to_string_lossy()
            .to_lowercase();
        state.rust_tool |= RUST_TOOLS.contains(&name.as_str());
        for directory in path.ancestors().skip(1) {
            if let Ok(info) = directory.metadata() {
                state.directories.insert((info.dev(), info.ino()));
            }
        }
    }
    Ok(state)
}

#[cfg(target_os = "macos")]
fn executables() -> io::Result<Vec<PathBuf>> {
    use std::ffi::OsString;
    use std::os::unix::ffi::OsStringExt;

    let mut pids: Vec<libc::pid_t> = Vec::new();
    let mut count = unsafe { libc::proc_listallpids(std::ptr::null_mut(), 0) };
    loop {
        if count <= 0 {
            return Err(io::Error::last_os_error());
        }
        // Запас: между вызовами появляются новые процессы.
        pids.resize(count as usize + 256, 0);
        let size = std::mem::size_of_val(pids.as_slice()) as libc::c_int;
        count = unsafe { libc::proc_listallpids(pids.as_mut_ptr().cast(), size) };
        if count > 0 && (count as usize) < pids.len() {
            pids.truncate(count as usize);
            break;
        }
    }
    let mut buffer = vec![0_u8; libc::PROC_PIDPATHINFO_MAXSIZE as usize];
    Ok(pids
        .into_iter()
        .filter(|pid| *pid > 0)
        .filter_map(|pid| {
            // Путь vnode от ядра: не зависит от argv[0] и регистра APFS.
            let length =
                unsafe { libc::proc_pidpath(pid, buffer.as_mut_ptr().cast(), buffer.len() as u32) };
            (length > 0)
                .then(|| PathBuf::from(OsString::from_vec(buffer[..length as usize].to_vec())))
        })
        .collect())
}

#[cfg(not(target_os = "macos"))]
fn executables() -> io::Result<Vec<PathBuf>> {
    Ok(std::fs::read_dir("/proc")?
        .flatten()
        .filter(|entry| {
            entry
                .file_name()
                .to_string_lossy()
                .bytes()
                .all(|byte| byte.is_ascii_digit())
        })
        .filter_map(|entry| std::fs::read_link(entry.path().join("exe")).ok())
        .collect())
}
