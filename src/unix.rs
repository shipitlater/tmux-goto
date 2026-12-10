//! `fork`, file-descriptor inheritance, and `setsid`.
//!
//! The sound worker is single-threaded and creates its supervisor with
//! [`fork`]. The supervisor and the player each call [`setsid`]. The player
//! is started with [`spawn_new_session`], which closes every inherited
//! descriptor except stdio. Nothing here re-execs the current binary.

use std::ffi::CString;
use std::io::{self, ErrorKind};
use std::os::fd::RawFd;
use std::time::Duration;

pub(crate) enum Fork {
    Parent(i32),
    Child,
}

pub(crate) struct Waited {
    pub exit_code: Option<i32>,
    pub signal: Option<i32>,
}

impl Waited {
    pub(crate) fn success(&self) -> bool {
        self.exit_code == Some(0)
    }

    /// Exit status as a shell-style code: a signal is a negative number.
    pub(crate) fn shell_code(&self) -> i32 {
        if let Some(code) = self.exit_code {
            code
        } else {
            -self.signal.unwrap_or(1)
        }
    }
}

pub(crate) fn fork() -> io::Result<Fork> {
    let pid = unsafe { libc::fork() };
    if pid < 0 {
        Err(io::Error::last_os_error())
    } else if pid == 0 {
        Ok(Fork::Child)
    } else {
        Ok(Fork::Parent(pid))
    }
}

pub(crate) fn setsid() -> io::Result<()> {
    if unsafe { libc::setsid() } < 0 {
        Err(io::Error::last_os_error())
    } else {
        Ok(())
    }
}

pub(crate) fn exit_now(status: i32) -> ! {
    unsafe { libc::_exit(status) }
}

pub(crate) fn close(fd: RawFd) {
    if fd >= 0 {
        unsafe { libc::close(fd) };
    }
}

pub(crate) fn pipe() -> io::Result<(RawFd, RawFd)> {
    let mut fds = [-1; 2];
    if unsafe { libc::pipe(fds.as_mut_ptr()) } != 0 {
        return Err(io::Error::last_os_error());
    }
    if let Err(err) = set_cloexec(fds[0]) {
        close(fds[0]);
        close(fds[1]);
        return Err(err);
    }
    if let Err(err) = set_cloexec(fds[1]) {
        close(fds[0]);
        close(fds[1]);
        return Err(err);
    }
    Ok((fds[0], fds[1]))
}

/// Point stdin, stdout, and stderr at `/dev/null`.
pub(crate) fn redirect_stdio_to_null() -> io::Result<()> {
    let fd = unsafe { libc::open(c"/dev/null".as_ptr(), libc::O_RDWR) };
    if fd < 0 {
        return Err(io::Error::last_os_error());
    }
    for target in 0..3 {
        if fd == target {
            continue;
        }
        if unsafe { libc::dup2(fd, target) } < 0 {
            let err = io::Error::last_os_error();
            close(fd);
            return Err(err);
        }
    }
    if fd >= 3 {
        close(fd);
    }
    Ok(())
}

/// Close descriptors from 3 up, except those listed in `keep`.
///
/// The bound follows the process table size and stops at 8192 so a raised
/// soft limit cannot turn cleanup into a long scan. The sound worker does not
/// open descriptors above that range.
pub(crate) fn close_extra_fds(keep: &[RawFd]) {
    let mut limit = unsafe { libc::getdtablesize() };
    if limit < 256 {
        limit = 256;
    }
    if limit > 8192 {
        limit = 8192;
    }
    for fd in 3..limit {
        if keep.contains(&fd) {
            continue;
        }
        close(fd);
    }
}

/// Run `argv` in a new session with stdio on `/dev/null` and no other fds.
///
/// `Err` means the program was not entered. The failed child is reaped.
pub(crate) fn spawn_new_session(argv: &[CString]) -> io::Result<i32> {
    if argv.is_empty() || argv.len() >= 8 {
        return Err(io::Error::new(ErrorKind::InvalidInput, "missing program"));
    }
    let (err_read, err_write) = pipe()?;
    match fork() {
        Ok(Fork::Parent(pid)) => {
            close(err_write);
            let errno = read_errno(err_read);
            close(err_read);
            match errno {
                Ok(None) => Ok(pid),
                Ok(Some(code)) => {
                    let _ = wait_pid(pid);
                    Err(io::Error::from_raw_os_error(code))
                }
                Err(err) => {
                    let _ = kill_group(pid, libc::SIGKILL);
                    let _ = wait_pid(pid);
                    Err(err)
                }
            }
        }
        Ok(Fork::Child) => {
            close(err_read);
            if setsid().is_err() {
                write_errno(err_write);
                exit_now(127);
            }
            if redirect_stdio_to_null().is_err() {
                write_errno(err_write);
                exit_now(127);
            }
            close_extra_fds(&[err_write]);
            let mut ptrs = [std::ptr::null::<libc::c_char>(); 8];
            if argv.len() >= ptrs.len() {
                write_errno(err_write);
                exit_now(127);
            }
            for (index, arg) in argv.iter().enumerate() {
                ptrs[index] = arg.as_ptr();
            }
            unsafe { libc::execvp(argv[0].as_ptr(), ptrs.as_ptr()) };
            write_errno(err_write);
            exit_now(127);
        }
        Err(err) => {
            close(err_read);
            close(err_write);
            Err(err)
        }
    }
}

pub(crate) fn write_all(fd: RawFd, mut bytes: &[u8]) -> io::Result<()> {
    while !bytes.is_empty() {
        let n = unsafe { libc::write(fd, bytes.as_ptr().cast(), bytes.len()) };
        if n < 0 {
            let err = io::Error::last_os_error();
            if err.kind() == ErrorKind::Interrupted {
                continue;
            }
            return Err(err);
        }
        bytes = &bytes[n as usize..];
    }
    Ok(())
}

pub(crate) enum ReadSome {
    Data,
    Eof,
}

pub(crate) fn read_some(fd: RawFd, max: usize) -> io::Result<ReadSome> {
    let mut buf = vec![0u8; max.max(1)];
    loop {
        let n = unsafe { libc::read(fd, buf.as_mut_ptr().cast(), max.max(1)) };
        if n == 0 {
            return Ok(ReadSome::Eof);
        }
        if n > 0 {
            return Ok(ReadSome::Data);
        }
        let err = io::Error::last_os_error();
        if err.kind() == ErrorKind::Interrupted {
            continue;
        }
        return Err(err);
    }
}

pub(crate) fn read_to_end(fd: RawFd) -> io::Result<Vec<u8>> {
    let mut out = Vec::new();
    let mut buf = [0u8; 256];
    loop {
        let n = unsafe { libc::read(fd, buf.as_mut_ptr().cast(), buf.len()) };
        if n == 0 {
            return Ok(out);
        }
        if n > 0 {
            out.extend_from_slice(&buf[..n as usize]);
            continue;
        }
        let err = io::Error::last_os_error();
        if err.kind() == ErrorKind::Interrupted {
            continue;
        }
        return Err(err);
    }
}

pub(crate) fn poll_read(fd: RawFd, timeout: Duration) -> io::Result<bool> {
    let mut slot = libc::pollfd {
        fd,
        events: libc::POLLIN,
        revents: 0,
    };
    let millis = timeout.as_millis().min(i32::MAX as u128) as libc::c_int;
    loop {
        let ready = unsafe { libc::poll(&mut slot, 1, millis) };
        if ready < 0 {
            let err = io::Error::last_os_error();
            if err.kind() == ErrorKind::Interrupted {
                continue;
            }
            return Err(err);
        }
        return Ok(ready > 0);
    }
}

pub(crate) fn try_wait(pid: i32) -> io::Result<Option<Waited>> {
    wait_flag(pid, libc::WNOHANG)
}

pub(crate) fn wait_pid(pid: i32) -> io::Result<Waited> {
    match wait_flag(pid, 0)? {
        Some(waited) => Ok(waited),
        None => Err(io::Error::new(
            ErrorKind::UnexpectedEof,
            "child wait returned no status",
        )),
    }
}

pub(crate) fn kill_group(pid: i32, signal: i32) -> io::Result<()> {
    if unsafe { libc::killpg(pid, signal) } == 0 {
        Ok(())
    } else {
        Err(io::Error::last_os_error())
    }
}

pub(crate) fn cstring_bytes(bytes: &[u8]) -> io::Result<CString> {
    CString::new(bytes)
        .map_err(|_| io::Error::new(ErrorKind::InvalidInput, "argument contains an interior nul"))
}

fn wait_flag(pid: i32, flags: i32) -> io::Result<Option<Waited>> {
    let mut status = 0;
    loop {
        let rc = unsafe { libc::waitpid(pid, &mut status, flags) };
        if rc == 0 {
            return Ok(None);
        }
        if rc > 0 {
            return Ok(Some(decode_status(status)));
        }
        let err = io::Error::last_os_error();
        if err.kind() == ErrorKind::Interrupted {
            continue;
        }
        return Err(err);
    }
}

fn decode_status(status: i32) -> Waited {
    if libc::WIFEXITED(status) {
        Waited {
            exit_code: Some(libc::WEXITSTATUS(status)),
            signal: None,
        }
    } else if libc::WIFSIGNALED(status) {
        Waited {
            exit_code: None,
            signal: Some(libc::WTERMSIG(status)),
        }
    } else {
        Waited {
            exit_code: None,
            signal: None,
        }
    }
}

fn set_cloexec(fd: RawFd) -> io::Result<()> {
    let flags = unsafe { libc::fcntl(fd, libc::F_GETFD) };
    if flags < 0 {
        return Err(io::Error::last_os_error());
    }
    if unsafe { libc::fcntl(fd, libc::F_SETFD, flags | libc::FD_CLOEXEC) } < 0 {
        Err(io::Error::last_os_error())
    } else {
        Ok(())
    }
}

fn read_errno(fd: RawFd) -> io::Result<Option<i32>> {
    let mut buf = [0u8; 4];
    let mut filled = 0;
    while filled < buf.len() {
        let n = unsafe { libc::read(fd, buf[filled..].as_mut_ptr().cast(), buf.len() - filled) };
        if n == 0 {
            return if filled == 0 {
                Ok(None)
            } else {
                Err(io::Error::new(ErrorKind::UnexpectedEof, "short exec error"))
            };
        }
        if n > 0 {
            filled += n as usize;
            continue;
        }
        let err = io::Error::last_os_error();
        if err.kind() == ErrorKind::Interrupted {
            continue;
        }
        return Err(err);
    }
    Ok(Some(i32::from_ne_bytes(buf)))
}

fn write_errno(fd: RawFd) {
    let code = io::Error::last_os_error()
        .raw_os_error()
        .unwrap_or(libc::EINVAL);
    let _ = write_all(fd, &code.to_ne_bytes());
}
