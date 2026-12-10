//! Raw mode, signal wakeups, and the cancellable tmux wait.
//!
//! [`Terminal::restore`] is idempotent. A second call, including [`Drop`],
//! does not emit another mode sequence. Signal handlers only set an atomic
//! flag and write one byte to a nonblocking self-pipe. Both pipe ends are
//! close-on-exec. A full pipe does not erase the flag.
//!
//! The idle poll and the in-flight tmux child share [`Terminal::poll_input`]
//! and one [`InputDecoder`]. Ordinary keys and mouse events that arrive during
//! a request stay queued until [`Terminal::take_pending`]. The wait never
//! exceeds [`IDLE_WAIT`]. `resolve_idle` runs only after that long with no
//! further input byte, so a child fd or a short wake cannot finish Esc early.
//! This module does not poll bells or move a tmux client.

use std::io::{self, Read};
use std::os::fd::{AsRawFd, FromRawFd, OwnedFd, RawFd};
use std::process::{Child, ChildStderr, ChildStdout, Command, ExitStatus, Stdio};
use std::sync::atomic::{AtomicBool, AtomicI32, AtomicU32, Ordering};
use std::time::{Duration, Instant};

use crate::tmux::{Error as TmuxError, Output};
use crate::ui::input::{Event, InputDecoder};

/// Upper bound for one wait in the idle loop and during a tmux request.
pub const IDLE_WAIT: Duration = Duration::from_millis(50);

/// How long an owned child may ignore SIGTERM before it is killed.
pub const CHILD_GRACE: Duration = Duration::from_millis(250);

const ENTER_SEQUENCE: &[u8] = b"\x1b[?1049h\x1b[?25l\x1b[?1000h\x1b[?1006h";
const RESTORE_INPUT_SEQUENCE: &[u8] = b"\x1b[?1006l\x1b[?1000l";
const RESTORE_SCREEN_SEQUENCE: &[u8] = b"\x1b[?1049l\x1b[?25h";

const QUIT_INT: u32 = 1;
const QUIT_TERM: u32 = 2;
const QUIT_HUP: u32 = 4;

static PIPE_WRITE: AtomicI32 = AtomicI32::new(-1);
static QUIT_BITS: AtomicU32 = AtomicU32::new(0);
static REDRAW: AtomicBool = AtomicBool::new(false);

std::thread_local! {
    static SESSION: std::cell::Cell<*mut State> = const { std::cell::Cell::new(std::ptr::null_mut()) };
}

/// Why the raw-mode UI is leaving.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Quit {
    CtrlC,
    Eof,
    Interrupt,
    Terminate,
    Hangup,
}

/// Readiness from one [`Terminal::wait`] call.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct WaitReady {
    pub stdin: bool,
    pub signal: bool,
    pub extra: Vec<bool>,
    pub timed_out: bool,
}

/// One step of the shared input wait.
///
/// `events` is empty while a tmux request is in flight. Those events are kept
/// in order by [`Terminal::take_pending`].
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Poll {
    pub events: Vec<Event>,
    pub redraw: bool,
    pub quit: Option<Quit>,
    pub extra_ready: bool,
}

struct SavedSignal {
    signal: i32,
    action: libc::sigaction,
}

struct OwnedChild {
    child: Child,
    stdout: Option<ChildStdout>,
    stderr: Option<ChildStderr>,
    out: Vec<u8>,
    err: Vec<u8>,
    stdout_open: bool,
    stderr_open: bool,
    status: Option<ExitStatus>,
    reaped: bool,
}

impl Drop for OwnedChild {
    fn drop(&mut self) {
        if self.reaped {
            return;
        }
        signal_pid(self.child.id(), libc::SIGKILL);
        let _ = wait_child(&mut self.child);
    }
}

impl OwnedChild {
    fn note_reaped(&mut self, status: ExitStatus) {
        self.status = Some(status);
        self.reaped = true;
    }

    fn output_fds(&self) -> Vec<RawFd> {
        let mut fds = Vec::with_capacity(2);
        if self.stdout_open {
            if let Some(stdout) = self.stdout.as_ref() {
                fds.push(stdout.as_raw_fd());
            }
        }
        if self.stderr_open {
            if let Some(stderr) = self.stderr.as_ref() {
                fds.push(stderr.as_raw_fd());
            }
        }
        fds
    }

    fn drain(&mut self) {
        if let Some(stdout) = self.stdout.as_mut() {
            drain_stream(stdout, &mut self.stdout_open, &mut self.out);
        }
        if let Some(stderr) = self.stderr.as_mut() {
            drain_stream(stderr, &mut self.stderr_open, &mut self.err);
        }
    }

    fn invalid_stream(&self) -> Option<&'static str> {
        if definitely_invalid(&self.out) {
            Some("stdout")
        } else if definitely_invalid(&self.err) {
            Some("stderr")
        } else {
            None
        }
    }

    fn force_kill(&mut self) {
        if self.reaped {
            return;
        }
        signal_pid(self.child.id(), libc::SIGKILL);
        if let Ok(status) = wait_child(&mut self.child) {
            self.note_reaped(status);
        }
    }

    fn take_captured(&mut self) -> (ExitStatus, Vec<u8>, Vec<u8>) {
        self.reaped = true;
        let status = self.status.take().expect("reaped child has a status");
        (
            status,
            std::mem::take(&mut self.out),
            std::mem::take(&mut self.err),
        )
    }
}

struct State {
    stdin: RawFd,
    stdout: RawFd,
    saved_termios: Option<libc::termios>,
    saved_flags: Option<i32>,
    tty_raw: bool,
    session_open: bool,
    stopped: bool,
    watch_stdin: bool,
    in_request: bool,
    redraw: bool,
    pipe_read: Option<OwnedFd>,
    pipe_write: Option<OwnedFd>,
    saved_signals: Vec<SavedSignal>,
    decoder: InputDecoder,
    last_input: Option<Instant>,
    pending: Vec<Event>,
    #[cfg(test)]
    idle_delays: Vec<Duration>,
    #[cfg(test)]
    wait_timeouts: Vec<Duration>,
    #[cfg(test)]
    input_age_override: Option<Duration>,
}

/// Raw-mode owner for one picker.
///
/// The session state is heap-allocated so the tmux executor can reach it
/// without borrowing this value. Do not call [`crate::tmux::run`] while a
/// method on this terminal is still running.
pub struct Terminal {
    state: Box<State>,
}

impl Drop for Terminal {
    fn drop(&mut self) {
        self.state.restore();
    }
}

impl Terminal {
    /// Use process stdin and stdout.
    pub fn new() -> Self {
        Self::from_fds(libc::STDIN_FILENO, libc::STDOUT_FILENO)
    }

    /// Borrow two descriptors. The caller keeps them open for the terminal's life.
    ///
    /// Both may be the same tty. The terminal does not close them.
    pub fn from_fds(stdin: RawFd, stdout: RawFd) -> Self {
        Self {
            state: Box::new(State::new(stdin, stdout)),
        }
    }

    /// Enable raw mode, the alternate screen, a hidden cursor, and SGR mouse.
    ///
    /// A second call while raw mode is active does nothing.
    pub fn setup(&mut self) -> io::Result<()> {
        self.state.setup()
    }

    /// Restore termios, the screen, and the previous signal handlers.
    ///
    /// Safe to call twice. The second call does not write another sequence.
    pub fn restore(&mut self) {
        self.state.restore();
    }

    /// Restore once and return the picker exit code: 0, or 1 when `error` is set.
    pub fn finish(&mut self, error: bool) -> i32 {
        self.state.end_raw(error)
    }

    /// Restore tty input, keep the last frame, and ignore SIGHUP.
    ///
    /// Later children inherit `SIG_IGN`. This does not kill a pane or switch
    /// client. The screen is restored by finish if its pane is still open.
    /// The cancellable executor stays active for the next command.
    pub fn begin_handoff(&mut self) {
        self.state.begin_handoff();
    }

    /// Columns and rows. A tty without a size reports 80 by 24.
    pub fn size(&self) -> (u16, u16) {
        self.state.size()
    }

    /// Write one frame or mode sequence. A closed tty is ignored.
    pub fn write(&mut self, data: &str) {
        self.state.write_bytes(data.as_bytes());
    }

    pub fn is_raw(&self) -> bool {
        self.state.tty_raw
    }

    /// True when the decoder is holding a partial Esc, CSI, SS3, or mouse sequence.
    pub fn input_pending(&self) -> bool {
        self.state.decoder.needs_more()
    }

    /// Wait until stdin, the signal pipe, or `extra` is ready.
    ///
    /// The timeout is capped at [`IDLE_WAIT`]. This does not decode input and
    /// does not call `resolve_idle`.
    pub fn wait(&mut self, extra: &[RawFd], timeout: Duration) -> io::Result<WaitReady> {
        self.state.wait(extra, timeout)
    }

    /// One shared wait used by the idle loop and by an in-flight tmux child.
    ///
    /// Decodes ready stdin into the terminal's decoder. `resolve_idle` runs
    /// only when [`IDLE_WAIT`] has passed since the last input byte.
    pub fn poll_input(&mut self, extra: &[RawFd]) -> io::Result<Poll> {
        self.state.poll_input(extra)
    }

    /// Events queued during the current or previous request, in arrival order.
    pub fn take_pending(&mut self) -> Vec<Event> {
        std::mem::take(&mut self.state.pending)
    }

    /// Whether SIGWINCH requested a redraw since the last call.
    pub fn take_redraw(&mut self) -> bool {
        let redraw = self.state.redraw;
        self.state.redraw = false;
        redraw
    }

    /// Run one child on this raw-mode session.
    ///
    /// Stdin is [`Stdio::null`]. A quit reaps the child, restores the terminal
    /// once, and returns [`TmuxError::Cancelled`]. A spawn, I/O, or UTF-8
    /// failure uses the same reap and restore and returns an error whose
    /// [`TmuxError::exit_code`] is 1. A finished child returns its output and
    /// leaves raw mode active.
    pub fn drive(&mut self, command: Command) -> Result<Output, TmuxError> {
        self.state.drive(command)
    }

    #[cfg(test)]
    fn signal_pipe(&self) -> Option<(RawFd, RawFd)> {
        Some((
            self.state.pipe_read.as_ref()?.as_raw_fd(),
            self.state.pipe_write.as_ref()?.as_raw_fd(),
        ))
    }

    #[cfg(test)]
    fn idle_resolve_delays(&self) -> &[Duration] {
        &self.state.idle_delays
    }
}

impl State {
    fn new(stdin: RawFd, stdout: RawFd) -> Self {
        Self {
            stdin,
            stdout,
            saved_termios: None,
            saved_flags: None,
            tty_raw: false,
            session_open: false,
            stopped: false,
            watch_stdin: true,
            in_request: false,
            redraw: false,
            pipe_read: None,
            pipe_write: None,
            saved_signals: Vec::new(),
            decoder: InputDecoder::new(),
            last_input: None,
            pending: Vec::new(),
            #[cfg(test)]
            idle_delays: Vec::new(),
            #[cfg(test)]
            wait_timeouts: Vec::new(),
            #[cfg(test)]
            input_age_override: None,
        }
    }

    fn setup(&mut self) -> io::Result<()> {
        if self.session_open {
            return Ok(());
        }
        let saved = read_termios(self.stdin)?;
        let flags = file_flags(self.stdin)?;
        let (read_fd, write_fd) = create_pipe()?;
        PIPE_WRITE.store(write_fd.as_raw_fd(), Ordering::SeqCst);
        QUIT_BITS.store(0, Ordering::SeqCst);
        REDRAW.store(false, Ordering::SeqCst);
        self.pipe_read = Some(read_fd);
        self.pipe_write = Some(write_fd);
        if let Err(err) = self.install_signals() {
            self.abandon_setup(Some(flags));
            return Err(err);
        }
        if let Err(err) = set_nonblocking(self.stdin) {
            self.abandon_setup(Some(flags));
            return Err(err);
        }
        let mut raw = saved;
        enable_raw(&mut raw);
        if let Err(err) = write_termios(self.stdin, &raw) {
            self.abandon_setup(Some(flags));
            return Err(err);
        }
        self.saved_termios = Some(saved);
        self.saved_flags = Some(flags);
        self.tty_raw = true;
        self.session_open = true;
        self.stopped = false;
        self.watch_stdin = true;
        self.decoder = InputDecoder::new();
        self.last_input = None;
        self.pending.clear();
        self.redraw = false;
        #[cfg(test)]
        self.idle_delays.clear();
        self.register();
        self.write_bytes(ENTER_SEQUENCE);
        Ok(())
    }

    fn abandon_setup(&mut self, flags: Option<i32>) {
        self.restore_signals();
        if let Some(flags) = flags {
            unsafe {
                libc::fcntl(self.stdin, libc::F_SETFL, flags);
            }
        }
        self.tty_raw = false;
        self.session_open = false;
        self.unregister();
    }

    fn restore(&mut self) {
        self.restore_tty();
        if self.session_open {
            self.write_bytes(RESTORE_SCREEN_SEQUENCE);
        }
        self.restore_signals();
        self.session_open = false;
        self.watch_stdin = false;
        self.in_request = false;
        self.redraw = false;
        self.unregister();
    }

    fn restore_tty(&mut self) {
        if !self.tty_raw {
            return;
        }
        self.tty_raw = false;
        self.write_bytes(RESTORE_INPUT_SEQUENCE);
        if let Some(saved) = self.saved_termios.take() {
            unsafe {
                let restored = libc::tcsetattr(self.stdin, libc::TCSAFLUSH, &saved);
                // stdin and stdout may be different descriptors. When stdin no
                // longer accepts the saved mode, the surviving stdout fd is
                // the terminal that must leave raw mode.
                if restored != 0 && self.stdout != self.stdin {
                    libc::tcsetattr(self.stdout, libc::TCSAFLUSH, &saved);
                }
            }
        }
        if let Some(flags) = self.saved_flags.take() {
            unsafe {
                libc::fcntl(self.stdin, libc::F_SETFL, flags);
            }
        }
    }

    fn end_raw(&mut self, error: bool) -> i32 {
        self.stopped = true;
        self.restore();
        if error {
            1
        } else {
            0
        }
    }

    fn begin_handoff(&mut self) {
        self.restore_tty();
        self.watch_stdin = false;
        unsafe {
            let mut action: libc::sigaction = std::mem::zeroed();
            action.sa_sigaction = libc::SIG_IGN;
            libc::sigemptyset(&mut action.sa_mask);
            libc::sigaction(libc::SIGHUP, &action, std::ptr::null_mut());
        }
    }

    fn size(&self) -> (u16, u16) {
        unsafe {
            let mut size: libc::winsize = std::mem::zeroed();
            if libc::ioctl(self.stdout, libc::TIOCGWINSZ, &mut size) == -1 {
                return (80, 24);
            }
            (size.ws_col, size.ws_row)
        }
    }

    fn register(&mut self) {
        let ptr: *mut State = self;
        SESSION.with(|slot| slot.set(ptr));
    }

    fn unregister(&self) {
        let ptr = self as *const State as *mut State;
        SESSION.with(|slot| {
            if slot.get() == ptr {
                slot.set(std::ptr::null_mut());
            }
        });
    }

    fn install_signals(&mut self) -> io::Result<()> {
        unsafe {
            let mut action: libc::sigaction = std::mem::zeroed();
            libc::sigemptyset(&mut action.sa_mask);
            action.sa_flags = 0;
            action.sa_sigaction = handle_quit as *const () as libc::sighandler_t;
            for signal in [libc::SIGINT, libc::SIGTERM, libc::SIGHUP] {
                let mut previous: libc::sigaction = std::mem::zeroed();
                if libc::sigaction(signal, &action, &mut previous) != 0 {
                    return Err(io::Error::last_os_error());
                }
                self.saved_signals.push(SavedSignal {
                    signal,
                    action: previous,
                });
            }
            action.sa_sigaction = handle_winch as *const () as libc::sighandler_t;
            let mut previous: libc::sigaction = std::mem::zeroed();
            if libc::sigaction(libc::SIGWINCH, &action, &mut previous) != 0 {
                return Err(io::Error::last_os_error());
            }
            self.saved_signals.push(SavedSignal {
                signal: libc::SIGWINCH,
                action: previous,
            });
            // EOF can arrive before waitpid observes exit. Wake without a timeout.
            action.sa_sigaction = handle_child as *const () as libc::sighandler_t;
            action.sa_flags = libc::SA_NOCLDSTOP | libc::SA_RESTART;
            let mut previous: libc::sigaction = std::mem::zeroed();
            if libc::sigaction(libc::SIGCHLD, &action, &mut previous) != 0 {
                return Err(io::Error::last_os_error());
            }
            self.saved_signals.push(SavedSignal {
                signal: libc::SIGCHLD,
                action: previous,
            });
        }
        Ok(())
    }

    fn restore_signals(&mut self) {
        for saved in self.saved_signals.drain(..) {
            unsafe {
                libc::sigaction(saved.signal, &saved.action, std::ptr::null_mut());
            }
        }
        PIPE_WRITE.store(-1, Ordering::SeqCst);
        self.pipe_read.take();
        self.pipe_write.take();
        QUIT_BITS.store(0, Ordering::SeqCst);
        REDRAW.store(false, Ordering::SeqCst);
    }

    fn write_bytes(&self, bytes: &[u8]) {
        let mut offset = 0;
        let mut stalls = 0;
        while offset < bytes.len() {
            let n = unsafe {
                libc::write(
                    self.stdout,
                    bytes[offset..].as_ptr() as *const libc::c_void,
                    bytes.len() - offset,
                )
            };
            if n > 0 {
                offset += n as usize;
                stalls = 0;
                continue;
            }
            if n < 0 {
                let err = io::Error::last_os_error();
                if err.kind() == io::ErrorKind::Interrupted {
                    continue;
                }
                if err.kind() == io::ErrorKind::WouldBlock && stalls < 20 {
                    stalls += 1;
                    std::thread::sleep(Duration::from_millis(1));
                    continue;
                }
            }
            return;
        }
    }

    fn input_timeout(&self) -> Duration {
        if self.decoder.needs_more() {
            if let Some(last) = self.last_input {
                return IDLE_WAIT.saturating_sub(last.elapsed());
            }
        }
        IDLE_WAIT
    }

    fn wait(&mut self, extra: &[RawFd], timeout: Duration) -> io::Result<WaitReady> {
        // macOS poll does not support terminal devices and ignores the timeout
        // when a tty is in the set. select waits on the tty, the self-pipe,
        // and the child pipes together.
        let budget = timeout.min(IDLE_WAIT);
        let started = Instant::now();
        let signal_fd = self.pipe_read.as_ref().map(|pipe| pipe.as_raw_fd());
        loop {
            // Probe even after the budget expires: input may have arrived while
            // this thread was descheduled.
            let remaining = budget.saturating_sub(started.elapsed());
            let mut read_set: libc::fd_set = unsafe { std::mem::zeroed() };
            unsafe { libc::FD_ZERO(&mut read_set) };
            let mut max_fd = -1;
            let mut arm = |fd: RawFd| {
                if fd < 0 || fd >= libc::FD_SETSIZE as RawFd {
                    return;
                }
                unsafe { libc::FD_SET(fd, &mut read_set) };
                max_fd = max_fd.max(fd);
            };
            if self.watch_stdin {
                arm(self.stdin);
            }
            if let Some(fd) = signal_fd {
                arm(fd);
            }
            for fd in extra {
                arm(*fd);
            }
            drop(arm);
            if max_fd < 0 {
                if !remaining.is_zero() {
                    std::thread::sleep(remaining);
                }
                return Ok(idle_ready(extra));
            }
            let mut tv = libc::timeval {
                tv_sec: remaining.as_secs() as libc::time_t,
                tv_usec: remaining.subsec_micros() as libc::suseconds_t,
            };
            #[cfg(test)]
            self.wait_timeouts.push(remaining);
            let rc = unsafe {
                libc::select(
                    max_fd + 1,
                    &mut read_set,
                    std::ptr::null_mut(),
                    std::ptr::null_mut(),
                    &mut tv,
                )
            };
            if rc < 0 {
                let err = io::Error::last_os_error();
                if err.kind() == io::ErrorKind::Interrupted {
                    if remaining.is_zero() {
                        return Ok(idle_ready(extra));
                    }
                    continue;
                }
                return Err(err);
            }
            if rc == 0 {
                return Ok(idle_ready(extra));
            }
            let ready = |fd: RawFd| fd >= 0 && unsafe { libc::FD_ISSET(fd, &read_set) };
            return Ok(WaitReady {
                stdin: self.watch_stdin && ready(self.stdin),
                signal: signal_fd.is_some_and(ready),
                extra: extra.iter().copied().map(ready).collect(),
                timed_out: false,
            });
        }
    }

    fn poll_input(&mut self, extra: &[RawFd]) -> io::Result<Poll> {
        let mut poll = self.poll_for(extra, self.input_timeout())?;
        if self.in_request {
            self.pending.append(&mut poll.events);
        }
        Ok(poll)
    }

    fn poll_for(&mut self, extra: &[RawFd], timeout: Duration) -> io::Result<Poll> {
        let ready = self.wait(extra, timeout)?;
        let mut poll = Poll {
            events: Vec::new(),
            redraw: self.redraw,
            quit: None,
            extra_ready: ready.extra.iter().any(|ready| *ready),
        };
        if ready.stdin {
            self.read_stdin(&mut poll)?;
        }
        if let Some(quit) = self.observe_signals() {
            if poll.quit.is_none() {
                poll.quit = Some(quit);
            }
        }
        poll.redraw = self.redraw;
        if poll.quit.is_none() {
            self.maybe_resolve_idle(&mut poll);
        }
        Ok(poll)
    }

    fn read_stdin(&mut self, poll: &mut Poll) -> io::Result<()> {
        let mut buf = [0u8; 1024];
        loop {
            let n =
                unsafe { libc::read(self.stdin, buf.as_mut_ptr() as *mut libc::c_void, buf.len()) };
            if n > 0 {
                let n = n as usize;
                self.last_input = Some(Instant::now());
                let events = self.decoder.feed(&buf[..n]);
                if events.iter().any(is_ctrl_c) {
                    poll.quit = Some(Quit::CtrlC);
                    return Ok(());
                }
                poll.events.extend(events);
                continue;
            }
            if n == 0 {
                poll.quit = Some(Quit::Eof);
                return Ok(());
            }
            let err = io::Error::last_os_error();
            if err.kind() == io::ErrorKind::Interrupted {
                continue;
            }
            if err.kind() == io::ErrorKind::WouldBlock {
                return Ok(());
            }
            poll.quit = Some(Quit::Eof);
            return Ok(());
        }
    }

    fn maybe_resolve_idle(&mut self, poll: &mut Poll) {
        if !self.decoder.needs_more() {
            return;
        }
        let Some(last) = self.last_input else {
            return;
        };
        let elapsed = last.elapsed();
        #[cfg(test)]
        let elapsed = self.input_age_override.unwrap_or(elapsed);
        if elapsed >= IDLE_WAIT {
            #[cfg(test)]
            self.idle_delays.push(elapsed);
            poll.events.extend(self.decoder.resolve_idle());
        }
    }

    fn observe_signals(&mut self) -> Option<Quit> {
        let mut bits = 0;
        for _ in 0..2 {
            self.drain_signal_pipe();
            bits |= QUIT_BITS.swap(0, Ordering::SeqCst);
            if REDRAW.swap(false, Ordering::SeqCst) {
                self.redraw = true;
            }
        }
        quit_from_bits(bits)
    }

    fn drain_signal_pipe(&self) {
        let Some(pipe) = self.pipe_read.as_ref() else {
            return;
        };
        let mut buf = [0u8; 256];
        loop {
            let n = unsafe {
                libc::read(
                    pipe.as_raw_fd(),
                    buf.as_mut_ptr() as *mut libc::c_void,
                    buf.len(),
                )
            };
            if n > 0 {
                continue;
            }
            if n == 0 {
                return;
            }
            let err = io::Error::last_os_error();
            if err.kind() == io::ErrorKind::Interrupted {
                continue;
            }
            return;
        }
    }

    fn drive(&mut self, command: Command) -> Result<Output, TmuxError> {
        if self.stopped {
            return Err(TmuxError::Cancelled);
        }
        if self.in_request {
            return Err(TmuxError::failed("a tmux request is already running"));
        }
        if !self.session_open {
            return Err(TmuxError::failed("raw mode is not active"));
        }
        self.in_request = true;
        let result = self.drive_in_request(command);
        self.in_request = false;
        result
    }

    fn drive_in_request(&mut self, command: Command) -> Result<Output, TmuxError> {
        let mut owned = self.spawn(command)?;
        loop {
            owned.drain();
            if let Some(stream) = owned.invalid_stream() {
                return self.abort(
                    Some(owned),
                    true,
                    TmuxError::failed(format!("tmux {stream} is not valid UTF-8")),
                );
            }
            match owned.child.try_wait() {
                Ok(Some(status)) => {
                    owned.note_reaped(status);
                    self.drain_after_exit(&mut owned);
                    if let Some(stream) = owned.invalid_stream() {
                        let err = TmuxError::failed(format!("tmux {stream} is not valid UTF-8"));
                        drop(owned);
                        self.end_raw(true);
                        return Err(err);
                    }
                    let mut poll = match self.poll_for(&[], Duration::ZERO) {
                        Ok(poll) => poll,
                        Err(err) => {
                            return self.abort(
                                Some(owned),
                                true,
                                TmuxError::failed(err.to_string()),
                            )
                        }
                    };
                    self.pending.append(&mut poll.events);
                    if poll.quit.is_some() {
                        drop(owned);
                        self.end_raw(false);
                        return Err(TmuxError::Cancelled);
                    }
                    let (status, out, err_bytes) = owned.take_captured();
                    drop(owned);
                    return match captured(status, out, err_bytes) {
                        Ok(output) => Ok(output),
                        Err(err) => {
                            self.end_raw(true);
                            Err(err)
                        }
                    };
                }
                Ok(None) => {}
                Err(err) => {
                    return self.abort(Some(owned), true, TmuxError::failed(err.to_string()));
                }
            }
            let fds = owned.output_fds();
            let poll = match self.poll_input(&fds) {
                Ok(poll) => poll,
                Err(err) => {
                    return self.abort(Some(owned), true, TmuxError::failed(err.to_string()));
                }
            };
            if poll.quit.is_some() {
                return self.abort(Some(owned), false, TmuxError::Cancelled);
            }
        }
    }

    fn spawn(&mut self, mut command: Command) -> Result<OwnedChild, TmuxError> {
        command.stdin(Stdio::null());
        command.stdout(Stdio::piped());
        command.stderr(Stdio::piped());
        let mut child = match command.spawn() {
            Ok(child) => child,
            Err(err) => {
                self.end_raw(true);
                return Err(TmuxError::Spawn(err));
            }
        };
        let stdout = match child.stdout.take() {
            Some(stdout) => stdout,
            None => return self.fail_spawned(child, "tmux stdout was not piped"),
        };
        let stderr = match child.stderr.take() {
            Some(stderr) => stderr,
            None => {
                drop(stdout);
                return self.fail_spawned(child, "tmux stderr was not piped");
            }
        };
        if let Err(err) = set_nonblocking(stdout.as_raw_fd()) {
            return self.fail_stdio(child, stdout, stderr, &err);
        }
        if let Err(err) = set_nonblocking(stderr.as_raw_fd()) {
            return self.fail_stdio(child, stdout, stderr, &err);
        }
        Ok(OwnedChild {
            child,
            stdout: Some(stdout),
            stderr: Some(stderr),
            out: Vec::new(),
            err: Vec::new(),
            stdout_open: true,
            stderr_open: true,
            status: None,
            reaped: false,
        })
    }

    fn fail_spawned(&mut self, mut child: Child, message: &str) -> Result<OwnedChild, TmuxError> {
        signal_pid(child.id(), libc::SIGKILL);
        let _ = wait_child(&mut child);
        self.end_raw(true);
        Err(TmuxError::failed(message))
    }

    fn fail_stdio(
        &mut self,
        mut child: Child,
        stdout: ChildStdout,
        stderr: ChildStderr,
        err: &io::Error,
    ) -> Result<OwnedChild, TmuxError> {
        drop(stdout);
        drop(stderr);
        signal_pid(child.id(), libc::SIGKILL);
        let _ = wait_child(&mut child);
        self.end_raw(true);
        Err(TmuxError::failed(err.to_string()))
    }

    fn abort(
        &mut self,
        mut owned: Option<OwnedChild>,
        error: bool,
        err: TmuxError,
    ) -> Result<Output, TmuxError> {
        self.stopped = true;
        if let Some(child) = owned.as_mut() {
            self.terminate(child);
        }
        drop(owned);
        self.end_raw(error);
        Err(err)
    }

    fn terminate(&mut self, owned: &mut OwnedChild) {
        if owned.reaped {
            owned.drain();
            return;
        }
        signal_pid(owned.child.id(), libc::SIGTERM);
        let deadline = Instant::now() + CHILD_GRACE;
        loop {
            owned.drain();
            match owned.child.try_wait() {
                Ok(Some(status)) => {
                    owned.note_reaped(status);
                    owned.drain();
                    return;
                }
                Ok(None) => {}
                Err(_) => {
                    owned.force_kill();
                    return;
                }
            }
            if Instant::now() >= deadline {
                owned.force_kill();
                return;
            }
            let fds = owned.output_fds();
            let remaining = deadline.saturating_duration_since(Instant::now());
            if self.wait(&fds, remaining).is_err() {
                std::thread::sleep(Duration::from_millis(10));
            }
        }
    }

    fn drain_after_exit(&mut self, owned: &mut OwnedChild) {
        let deadline = Instant::now() + CHILD_GRACE;
        while owned.stdout_open || owned.stderr_open {
            owned.drain();
            if !owned.stdout_open && !owned.stderr_open {
                break;
            }
            if Instant::now() >= deadline {
                break;
            }
            let fds = owned.output_fds();
            let _ = self.wait(&fds, Duration::from_millis(50));
        }
    }
}

/// True when a raw-mode terminal on this thread should drive `tmux` commands.
pub(crate) fn session_active() -> bool {
    SESSION.with(|slot| !slot.get().is_null())
}

/// Drive one tmux child through the active raw-mode session.
///
/// # Safety
///
/// The session pointer refers to the heap state of the active [`Terminal`].
/// The caller must not use that `Terminal` again until this returns.
pub(crate) fn drive_current(command: Command) -> Result<Output, TmuxError> {
    SESSION.with(|slot| {
        let ptr = slot.get();
        if ptr.is_null() {
            return Err(TmuxError::failed("raw mode ended during tmux execution"));
        }
        // The terminal stays on the caller's stack. This thread does not
        // borrow it again until the command returns.
        unsafe { (*ptr).drive(command) }
    })
}

extern "C" fn handle_quit(signal: libc::c_int) {
    let bit = if signal == libc::SIGTERM {
        QUIT_TERM
    } else if signal == libc::SIGHUP {
        QUIT_HUP
    } else {
        QUIT_INT
    };
    QUIT_BITS.fetch_or(bit, Ordering::SeqCst);
    poke_pipe();
}

extern "C" fn handle_winch(_signal: libc::c_int) {
    REDRAW.store(true, Ordering::SeqCst);
    poke_pipe();
}

extern "C" fn handle_child(_signal: libc::c_int) {
    poke_pipe();
}

#[cfg(target_os = "macos")]
fn errno_location() -> *mut libc::c_int {
    unsafe { libc::__error() }
}

#[cfg(target_os = "linux")]
fn errno_location() -> *mut libc::c_int {
    unsafe { libc::__errno_location() }
}

fn poke_pipe() {
    let fd = PIPE_WRITE.load(Ordering::SeqCst);
    if fd < 0 {
        return;
    }
    let byte = 1u8;
    unsafe {
        let errno = errno_location();
        let saved = *errno;
        libc::write(fd, &byte as *const u8 as *const libc::c_void, 1);
        *errno = saved;
    }
}

fn quit_from_bits(bits: u32) -> Option<Quit> {
    if bits & QUIT_INT != 0 {
        Some(Quit::Interrupt)
    } else if bits & QUIT_TERM != 0 {
        Some(Quit::Terminate)
    } else if bits & QUIT_HUP != 0 {
        Some(Quit::Hangup)
    } else {
        None
    }
}

fn is_ctrl_c(event: &Event) -> bool {
    matches!(event, Event::Key(key) if key.name == "ctrl-c")
}

fn definitely_invalid(bytes: &[u8]) -> bool {
    match std::str::from_utf8(bytes) {
        Ok(_) => false,
        Err(err) => err.error_len().is_some(),
    }
}

fn captured(status: ExitStatus, out: Vec<u8>, err: Vec<u8>) -> Result<Output, TmuxError> {
    Ok(Output {
        status,
        stdout: utf8_output(out, "stdout")?,
        stderr: utf8_output(err, "stderr")?,
    })
}

fn utf8_output(bytes: Vec<u8>, stream: &str) -> Result<String, TmuxError> {
    String::from_utf8(bytes)
        .map_err(|_| TmuxError::failed(format!("tmux {stream} is not valid UTF-8")))
}

fn drain_stream(stream: &mut impl Read, open: &mut bool, buf: &mut Vec<u8>) {
    if !*open {
        return;
    }
    let mut tmp = [0u8; 16384];
    loop {
        match stream.read(&mut tmp) {
            Ok(0) => {
                *open = false;
                return;
            }
            Ok(n) => buf.extend_from_slice(&tmp[..n]),
            Err(err) if err.kind() == io::ErrorKind::WouldBlock => return,
            Err(err) if err.kind() == io::ErrorKind::Interrupted => continue,
            Err(_) => {
                *open = false;
                return;
            }
        }
    }
}

fn signal_pid(pid: u32, signal: i32) {
    if pid == 0 {
        return;
    }
    unsafe {
        libc::kill(pid as libc::pid_t, signal);
    }
}

fn wait_child(child: &mut Child) -> io::Result<ExitStatus> {
    loop {
        match child.wait() {
            Ok(status) => return Ok(status),
            Err(err) if err.kind() == io::ErrorKind::Interrupted => continue,
            Err(err) => return Err(err),
        }
    }
}

fn idle_ready(extra: &[RawFd]) -> WaitReady {
    WaitReady {
        stdin: false,
        signal: false,
        extra: vec![false; extra.len()],
        timed_out: true,
    }
}

fn read_termios(fd: RawFd) -> io::Result<libc::termios> {
    unsafe {
        let mut termios = std::mem::zeroed();
        if libc::tcgetattr(fd, &mut termios) != 0 {
            return Err(io::Error::last_os_error());
        }
        Ok(termios)
    }
}

fn write_termios(fd: RawFd, termios: &libc::termios) -> io::Result<()> {
    let rc = unsafe { libc::tcsetattr(fd, libc::TCSAFLUSH, termios) };
    if rc != 0 {
        Err(io::Error::last_os_error())
    } else {
        Ok(())
    }
}

fn enable_raw(termios: &mut libc::termios) {
    termios.c_iflag &= !(libc::BRKINT | libc::ICRNL | libc::INPCK | libc::ISTRIP | libc::IXON);
    termios.c_oflag &= !libc::OPOST;
    termios.c_cflag &= !(libc::CSIZE | libc::PARENB);
    termios.c_cflag |= libc::CS8;
    termios.c_lflag &= !(libc::ECHO | libc::ICANON | libc::IEXTEN | libc::ISIG);
    termios.c_cc[libc::VMIN] = 1;
    termios.c_cc[libc::VTIME] = 0;
}

fn file_flags(fd: RawFd) -> io::Result<i32> {
    let flags = unsafe { libc::fcntl(fd, libc::F_GETFL) };
    if flags < 0 {
        Err(io::Error::last_os_error())
    } else {
        Ok(flags)
    }
}

fn set_nonblocking(fd: RawFd) -> io::Result<()> {
    let flags = file_flags(fd)?;
    let rc = unsafe { libc::fcntl(fd, libc::F_SETFL, flags | libc::O_NONBLOCK) };
    if rc < 0 {
        Err(io::Error::last_os_error())
    } else {
        Ok(())
    }
}

fn set_cloexec(fd: RawFd) -> io::Result<()> {
    let flags = unsafe { libc::fcntl(fd, libc::F_GETFD) };
    if flags < 0 {
        return Err(io::Error::last_os_error());
    }
    let rc = unsafe { libc::fcntl(fd, libc::F_SETFD, flags | libc::FD_CLOEXEC) };
    if rc < 0 {
        Err(io::Error::last_os_error())
    } else {
        Ok(())
    }
}

fn create_pipe() -> io::Result<(OwnedFd, OwnedFd)> {
    let mut fds = [0; 2];
    let rc = unsafe { libc::pipe(fds.as_mut_ptr()) };
    if rc != 0 {
        return Err(io::Error::last_os_error());
    }
    let read = unsafe { OwnedFd::from_raw_fd(fds[0]) };
    let write = unsafe { OwnedFd::from_raw_fd(fds[1]) };
    set_cloexec(read.as_raw_fd())?;
    set_cloexec(write.as_raw_fd())?;
    set_nonblocking(read.as_raw_fd())?;
    set_nonblocking(write.as_raw_fd())?;
    Ok((read, write))
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::tmux;
    use crate::ui::input::{Key, Mouse};
    use std::fs::File;
    use std::os::unix::fs::PermissionsExt;
    use std::path::{Path, PathBuf};
    use std::sync::atomic::{AtomicBool, AtomicU64, Ordering as AtomicOrdering};
    use std::sync::Arc;
    use std::sync::{Mutex, MutexGuard};
    use std::thread;

    static TEST_LOCK: Mutex<()> = Mutex::new(());
    static NEXT_DIR: AtomicU64 = AtomicU64::new(0);

    fn test_lock() -> MutexGuard<'static, ()> {
        TEST_LOCK.lock().unwrap_or_else(|err| err.into_inner())
    }

    struct PtyPair {
        slave: OwnedFd,
        master_fd: RawFd,
        output: Arc<Mutex<Vec<u8>>>,
        close_master: Arc<AtomicBool>,
        reader: Option<thread::JoinHandle<()>>,
    }

    impl PtyPair {
        fn open() -> Self {
            let mut master_fd = -1;
            let mut slave_fd = -1;
            let mut size = libc::winsize {
                ws_row: 24,
                ws_col: 80,
                ws_xpixel: 0,
                ws_ypixel: 0,
            };
            let opened = unsafe {
                openpty(
                    &mut master_fd,
                    &mut slave_fd,
                    std::ptr::null_mut(),
                    std::ptr::null_mut(),
                    (&mut size as *mut libc::winsize).cast(),
                )
            };
            assert_eq!(opened, 0, "openpty: {}", io::Error::last_os_error());
            unsafe {
                assert_eq!(libc::ioctl(master_fd, libc::TIOCSWINSZ, &mut size), 0);
                assert_eq!(libc::fcntl(master_fd, libc::F_SETFD, libc::FD_CLOEXEC), 0);
                assert_eq!(libc::fcntl(slave_fd, libc::F_SETFD, libc::FD_CLOEXEC), 0);
                let flags = libc::fcntl(master_fd, libc::F_GETFL);
                assert!(flags >= 0);
                assert_eq!(
                    libc::fcntl(master_fd, libc::F_SETFL, flags | libc::O_NONBLOCK),
                    0
                );
            }
            let master = unsafe { File::from_raw_fd(master_fd) };
            let output = Arc::new(Mutex::new(Vec::new()));
            let close_master = Arc::new(AtomicBool::new(false));
            let output_for_reader = Arc::clone(&output);
            let close_for_reader = Arc::clone(&close_master);
            let reader = thread::spawn(move || {
                drain_master(master, master_fd, output_for_reader, close_for_reader);
            });
            Self {
                slave: unsafe { OwnedFd::from_raw_fd(slave_fd) },
                master_fd,
                output,
                close_master,
                reader: Some(reader),
            }
        }

        fn slave_fd(&self) -> RawFd {
            self.slave.as_raw_fd()
        }

        fn master_fd(&self) -> RawFd {
            self.master_fd
        }

        fn read_master(&self) -> Vec<u8> {
            // The reader polls the master. A sequence written immediately
            // before this snapshot can still be sitting in the kernel buffer,
            // so wait until the capture stops growing for a settle window.
            // The deadline is generous because a loaded or emulated machine
            // (Rosetta, shared CI runners) can starve the reader thread far
            // longer than a fixed handful of polls.
            let deadline = Instant::now() + Duration::from_secs(10);
            let mut seen = self.captured();
            let mut stable_since = Instant::now();
            loop {
                thread::sleep(Duration::from_millis(10));
                let next = self.captured();
                if next != seen {
                    seen = next;
                    stable_since = Instant::now();
                } else if stable_since.elapsed() >= Duration::from_millis(300) {
                    return seen;
                }
                if Instant::now() >= deadline {
                    return seen;
                }
            }
        }

        fn wait_for_bytes(&self, needle: &[u8]) {
            // Sync point for tests that cancel or restore right after setup:
            // the enter sequence must be captured before drive/restore can
            // race the reader thread on a slow machine.
            let deadline = Instant::now() + Duration::from_secs(10);
            while !self.captured().windows(needle.len()).any(|w| w == needle) {
                assert!(
                    Instant::now() < deadline,
                    "timed out waiting for {needle:?} in master output"
                );
                thread::sleep(Duration::from_millis(5));
            }
        }

        fn captured(&self) -> Vec<u8> {
            self.output
                .lock()
                .unwrap_or_else(|err| err.into_inner())
                .clone()
        }
    }

    impl Drop for PtyPair {
        fn drop(&mut self) {
            self.close_master.store(true, AtomicOrdering::SeqCst);
            if let Some(reader) = self.reader.take() {
                let _ = reader.join();
            }
        }
    }

    fn drain_master(
        mut master: File,
        fd: RawFd,
        output: Arc<Mutex<Vec<u8>>>,
        close_master: Arc<AtomicBool>,
    ) {
        let mut buf = [0u8; 4096];
        // Keep the master open until the test drops the pty. Closing it on a
        // Linux EIO or a select error makes tcgetattr on the slave fail.
        while !close_master.load(AtomicOrdering::SeqCst) {
            let mut pollfd = libc::pollfd {
                fd,
                events: libc::POLLIN,
                revents: 0,
            };
            let rc = unsafe { libc::poll(&mut pollfd, 1, 20) };
            if rc <= 0 {
                if rc < 0 && io::Error::last_os_error().kind() == io::ErrorKind::Interrupted {
                    continue;
                }
                continue;
            }
            let mut captured = output.lock().unwrap_or_else(|err| err.into_inner());
            let idle = loop {
                match master.read(&mut buf) {
                    Ok(0) => break true,
                    Ok(n) => captured.extend_from_slice(&buf[..n]),
                    Err(err) if err.kind() == io::ErrorKind::Interrupted => continue,
                    Err(_) => break true,
                }
            };
            drop(captured);
            if idle {
                thread::sleep(Duration::from_millis(5));
            }
        }
    }

    #[link(name = "util")]
    unsafe extern "C" {
        fn openpty(
            amaster: *mut i32,
            aslave: *mut i32,
            name: *mut i8,
            termp: *mut libc::c_void,
            winp: *mut libc::c_void,
        ) -> i32;
    }

    struct TempDir(PathBuf);

    impl TempDir {
        fn new() -> Self {
            let path = std::env::temp_dir().join(format!(
                "tmux-goto-term-{}-{}",
                std::process::id(),
                NEXT_DIR.fetch_add(1, AtomicOrdering::Relaxed)
            ));
            std::fs::create_dir_all(&path).unwrap();
            Self(path)
        }

        fn path(&self) -> &Path {
            &self.0
        }
    }

    impl Drop for TempDir {
        fn drop(&mut self) {
            let _ = std::fs::remove_dir_all(&self.0);
        }
    }

    fn termios_of(fd: RawFd) -> libc::termios {
        let mut last = io::Error::from_raw_os_error(libc::EIO);
        for _ in 0..20 {
            match read_termios(fd) {
                Ok(termios) => return termios,
                Err(err) if err.raw_os_error() == Some(libc::EIO) => {
                    last = err;
                    thread::sleep(Duration::from_millis(5));
                }
                Err(err) => panic!("tcgetattr: {err}"),
            }
        }
        panic!("tcgetattr: {last}");
    }

    fn same_termios(left: &libc::termios, right: &libc::termios) -> bool {
        left.c_iflag == right.c_iflag
            && left.c_oflag == right.c_oflag
            && left.c_cflag == right.c_cflag
            && left.c_lflag == right.c_lflag
            && left.c_cc == right.c_cc
    }

    fn handler_bits(signal: i32) -> usize {
        unsafe {
            let mut action: libc::sigaction = std::mem::zeroed();
            assert_eq!(libc::sigaction(signal, std::ptr::null(), &mut action), 0);
            action.sa_sigaction as usize
        }
    }

    fn contains(haystack: &[u8], needle: &[u8]) -> bool {
        haystack
            .windows(needle.len())
            .any(|window| window == needle)
    }

    fn count(haystack: &[u8], needle: &[u8]) -> usize {
        haystack
            .windows(needle.len())
            .filter(|window| *window == needle)
            .count()
    }

    fn write_master(fd: RawFd, bytes: &[u8]) {
        let mut offset = 0;
        let mut stalls = 0;
        while offset < bytes.len() {
            let n = unsafe {
                libc::write(
                    fd,
                    bytes[offset..].as_ptr() as *const libc::c_void,
                    bytes.len() - offset,
                )
            };
            if n > 0 {
                offset += n as usize;
                stalls = 0;
                continue;
            }
            let err = io::Error::last_os_error();
            if err.kind() == io::ErrorKind::Interrupted {
                continue;
            }
            if err.kind() == io::ErrorKind::WouldBlock && stalls < 50 {
                stalls += 1;
                thread::sleep(Duration::from_millis(1));
                continue;
            }
            panic!("write pty: {err}");
        }
    }

    fn python(script: &str) -> Command {
        let mut command = Command::new("python3");
        command.arg("-c").arg(script);
        command
    }

    fn wait_for_file(path: &Path) -> bool {
        let deadline = Instant::now() + Duration::from_secs(8);
        loop {
            if std::fs::read_to_string(path)
                .ok()
                .is_some_and(|text| !text.trim().is_empty())
            {
                return true;
            }
            if Instant::now() >= deadline {
                return false;
            }
            thread::sleep(Duration::from_millis(5));
        }
    }

    fn assert_reaped(pid: i32) {
        let mut status = 0;
        let rc = unsafe { libc::waitpid(pid, &mut status, libc::WNOHANG) };
        if rc == 0 {
            unsafe {
                libc::kill(pid, libc::SIGKILL);
                libc::waitpid(pid, &mut status, 0);
            }
            panic!("child {pid} was still running");
        }
        if rc == pid {
            panic!("child {pid} was a zombie");
        }
        let err = io::Error::last_os_error();
        assert_eq!(
            err.raw_os_error(),
            Some(libc::ECHILD),
            "waitpid {pid}: {err}"
        );
    }

    fn read_pid(path: &Path) -> i32 {
        let text = std::fs::read_to_string(path).unwrap_or_default();
        text.trim()
            .parse()
            .unwrap_or_else(|_| panic!("pid file {text:?}"))
    }

    fn bad_fd(fd: RawFd) -> bool {
        let rc = unsafe { libc::fcntl(fd, libc::F_GETFD) };
        rc < 0 && io::Error::last_os_error().raw_os_error() == Some(libc::EBADF)
    }

    fn is_cloexec(fd: RawFd) -> bool {
        let flags = unsafe { libc::fcntl(fd, libc::F_GETFD) };
        flags >= 0 && flags & libc::FD_CLOEXEC != 0
    }

    #[test]
    fn restore_is_idempotent_and_returns_handlers() {
        let _lock = test_lock();
        let pty = PtyPair::open();
        let previous = [
            handler_bits(libc::SIGINT),
            handler_bits(libc::SIGTERM),
            handler_bits(libc::SIGHUP),
            handler_bits(libc::SIGWINCH),
            handler_bits(libc::SIGCHLD),
        ];
        let before = termios_of(pty.slave_fd());
        let mut terminal = Terminal::from_fds(pty.slave_fd(), pty.slave_fd());
        terminal.setup().unwrap();
        pty.wait_for_bytes(b"\x1b[?1049h");
        terminal.setup().unwrap();
        assert_eq!(terminal.size(), (80, 24));
        let raw = termios_of(pty.slave_fd());
        assert!(!same_termios(&raw, &before));
        assert_eq!(raw.c_lflag & libc::ICANON, 0);
        assert_eq!(raw.c_lflag & libc::ECHO, 0);
        assert_eq!(raw.c_lflag & libc::ISIG, 0);
        for (signal, previous_handler) in [
            libc::SIGINT,
            libc::SIGTERM,
            libc::SIGHUP,
            libc::SIGWINCH,
            libc::SIGCHLD,
        ]
        .into_iter()
        .zip(previous)
        {
            assert_ne!(handler_bits(signal), previous_handler, "signal {signal}");
        }
        let (pipe_read, pipe_write) = terminal.signal_pipe().unwrap();
        assert!(is_cloexec(pipe_read));
        assert!(is_cloexec(pipe_write));
        terminal.restore();
        terminal.restore();
        assert!(same_termios(&termios_of(pty.slave_fd()), &before));
        for (signal, previous_handler) in [
            libc::SIGINT,
            libc::SIGTERM,
            libc::SIGHUP,
            libc::SIGWINCH,
            libc::SIGCHLD,
        ]
        .into_iter()
        .zip(previous)
        {
            assert_eq!(handler_bits(signal), previous_handler, "signal {signal}");
        }
        drop(terminal);
        assert!(bad_fd(pipe_read), "signal pipe read end leaked");
        assert!(bad_fd(pipe_write), "signal pipe write end leaked");
        let data = pty.read_master();
        assert_eq!(count(&data, b"\x1b[?1049h"), 1);
        assert_eq!(count(&data, b"\x1b[?1049l"), 1);
        for sequence in [
            b"\x1b[?1000h".as_slice(),
            b"\x1b[?1006h".as_slice(),
            b"\x1b[?25l".as_slice(),
            b"\x1b[?1000l".as_slice(),
            b"\x1b[?1006l".as_slice(),
            b"\x1b[?25h".as_slice(),
        ] {
            assert!(
                contains(&data, sequence),
                "{sequence:?} missing from {data:?}"
            );
        }
    }

    #[derive(Clone, Copy, Debug)]
    enum ChildKind {
        Sleep,
        Ignore,
        Flood,
        ClosedPipes,
    }

    #[derive(Clone, Copy, Debug)]
    enum Cancel {
        CtrlC,
        Eof,
        Interrupt,
        Terminate,
        Hangup,
    }

    #[test]
    fn cancel_reaps_sleeping_ignored_and_flooding_children() {
        let _lock = test_lock();
        for kind in [
            ChildKind::Sleep,
            ChildKind::Ignore,
            ChildKind::Flood,
            ChildKind::ClosedPipes,
        ] {
            for cancel in [
                Cancel::CtrlC,
                Cancel::Eof,
                Cancel::Interrupt,
                Cancel::Terminate,
                Cancel::Hangup,
            ] {
                cancel_case(kind, cancel);
            }
        }
    }

    fn cancel_case(kind: ChildKind, cancel: Cancel) {
        let dir = TempDir::new();
        let ready = dir.path().join("ready");
        let pty = PtyPair::open();
        let before = termios_of(pty.slave_fd());
        // EOF keeps this slave open and leaves the master in place. Closing
        // the master delivers EOF, and Linux then returns EIO from tcgetattr,
        // which is not evidence that raw mode was undone.
        let eof_stdin = if matches!(cancel, Cancel::Eof) {
            let fd = unsafe { libc::dup(pty.slave_fd()) };
            assert!(fd >= 0, "dup pty slave: {}", io::Error::last_os_error());
            Some(unsafe { OwnedFd::from_raw_fd(fd) })
        } else {
            None
        };
        let stdin = eof_stdin.as_ref().map(OwnedFd::as_raw_fd).unwrap_or(pty.slave_fd());
        let mut terminal = Terminal::from_fds(stdin, pty.slave_fd());
        terminal.setup().unwrap();
        pty.wait_for_bytes(b"\x1b[?1049h");
        // Swap stdin for a pipe only after raw mode is saved. Closing the
        // write end is a real EOF, and the slave fd stays open so the restore
        // can be read back. Doing this before drive avoids EBADF from select.
        let eof_write = if matches!(cancel, Cancel::Eof) {
            let mut pipe = [0; 2];
            assert_eq!(
                unsafe { libc::pipe(pipe.as_mut_ptr()) },
                0,
                "pipe: {}",
                io::Error::last_os_error()
            );
            assert_eq!(
                unsafe { libc::dup2(pipe[0], stdin) },
                stdin,
                "dup2 pipe: {}",
                io::Error::last_os_error()
            );
            unsafe { libc::close(pipe[0]) };
            assert_eq!(
                unsafe { libc::fcntl(pipe[1], libc::F_SETFD, libc::FD_CLOEXEC) },
                0,
                "cloexec eof pipe: {}",
                io::Error::last_os_error()
            );
            Some(pipe[1])
        } else {
            None
        };
        let script = child_script(kind, &ready);
        let command = python(&script);
        let ready_for_watcher = ready.clone();
        let master_fd = pty.master_fd();
        let watcher = match cancel {
            Cancel::Eof => {
                let write_end = eof_write.expect("eof pipe");
                thread::spawn(move || {
                    if wait_for_file(&ready_for_watcher) {
                        unsafe { libc::close(write_end) };
                    }
                })
            }
            other => thread::spawn(move || {
                if !wait_for_file(&ready_for_watcher) {
                    return;
                }
                if matches!(kind, ChildKind::Flood) {
                    thread::sleep(Duration::from_millis(80));
                }
                match other {
                    Cancel::CtrlC => {
                        let byte = [0x03u8];
                        unsafe {
                            libc::write(master_fd, byte.as_ptr() as *const libc::c_void, 1);
                        }
                    }
                    Cancel::Interrupt => {
                        unsafe { libc::kill(std::process::id() as i32, libc::SIGINT) };
                    }
                    Cancel::Terminate => {
                        unsafe { libc::kill(std::process::id() as i32, libc::SIGTERM) };
                    }
                    Cancel::Hangup => {
                        unsafe { libc::kill(std::process::id() as i32, libc::SIGHUP) };
                    }
                    Cancel::Eof => {}
                }
            }),
        };
        let started = Instant::now();
        let result = terminal.drive(command);
        let elapsed = started.elapsed();
        watcher.join().unwrap();
        let err = result.expect_err(&format!("{kind:?} {cancel:?}"));
        assert!(
            matches!(err, TmuxError::Cancelled),
            "{kind:?} {cancel:?}: {err}"
        );
        assert_eq!(err.exit_code(), 0, "{kind:?} {cancel:?}");
        let now = read_termios(pty.slave_fd()).unwrap_or_else(|err| {
            panic!("{kind:?} {cancel:?} tcgetattr on the open slave: {err}")
        });
        assert!(
            same_termios(&now, &before),
            "{kind:?} {cancel:?} did not restore termios"
        );
        assert!(!terminal.is_raw());
        let pid = read_pid(&ready);
        assert_reaped(pid);
        if matches!(kind, ChildKind::Ignore | ChildKind::Flood) {
            assert!(
                elapsed >= Duration::from_millis(200),
                "{kind:?} {cancel:?} returned in {elapsed:?}"
            );
        }
        assert!(
            elapsed < Duration::from_secs(5),
            "{kind:?} {cancel:?} hung for {elapsed:?}"
        );
        drop(terminal);
        // Read the restore sequence while the master is still open.
        let data = pty.read_master();
        assert_eq!(
            count(&data, b"\x1b[?1049h"),
            1,
            "{kind:?} {cancel:?} {data:?}"
        );
        assert_eq!(
            count(&data, b"\x1b[?1049l"),
            1,
            "{kind:?} {cancel:?} {data:?}"
        );
        assert!(contains(&data, b"\x1b[?25h"), "{kind:?} {cancel:?}");
        assert!(contains(&data, b"\x1b[?1006l"), "{kind:?} {cancel:?}");
        drop(eof_stdin);
    }

    fn child_script(kind: ChildKind, ready: &Path) -> String {
        let ready = ready.display().to_string();
        match kind {
            ChildKind::Sleep => format!(
                "import os, time\nopen({ready:?}, 'w').write(str(os.getpid()))\ntime.sleep(15)\n"
            ),
            ChildKind::Ignore => format!(
                "import os, signal, time\nsignal.signal(signal.SIGTERM, signal.SIG_IGN)\nopen({ready:?}, 'w').write(str(os.getpid()))\ntime.sleep(15)\n"
            ),
            ChildKind::Flood => format!(
                "import os, signal, sys, time\nsignal.signal(signal.SIGTERM, signal.SIG_IGN)\nopen({ready:?}, 'w').write(str(os.getpid()))\nchunk = b'x' * (64 * 1024)\nfor _ in range(8):\n    sys.stdout.buffer.write(chunk)\n    sys.stderr.buffer.write(chunk)\ntry:\n    sys.stdout.buffer.flush()\n    sys.stderr.buffer.flush()\nexcept BrokenPipeError:\n    pass\ntime.sleep(15)\n"
            ),
            ChildKind::ClosedPipes => format!(
                "import os, time\nos.close(1)\nos.close(2)\nopen({ready:?}, 'w').write(str(os.getpid()))\ntime.sleep(15)\n"
            ),
        }
    }

    #[test]
    fn stopped_drive_does_not_spawn() {
        let _lock = test_lock();
        let dir = TempDir::new();
        let ready = dir.path().join("ready");
        let marker = dir.path().join("second");
        let pty = PtyPair::open();
        let mut terminal = Terminal::from_fds(pty.slave_fd(), pty.slave_fd());
        terminal.setup().unwrap();
        pty.wait_for_bytes(b"\x1b[?1049h");
        let ready_watcher = ready.clone();
        let master_fd = pty.master_fd();
        let watcher = thread::spawn(move || {
            if wait_for_file(&ready_watcher) {
                let byte = [0x03u8];
                unsafe {
                    libc::write(master_fd, byte.as_ptr() as *const libc::c_void, 1);
                }
            }
        });
        let err = terminal
            .drive(python(&child_script(ChildKind::Sleep, &ready)))
            .unwrap_err();
        watcher.join().unwrap();
        assert!(matches!(err, TmuxError::Cancelled));
        assert_reaped(read_pid(&ready));
        let script = format!("open({:?}, 'w').close()\n", marker);
        let again = terminal.drive(python(&script)).unwrap_err();
        assert!(matches!(again, TmuxError::Cancelled));
        assert!(!marker.exists());
    }

    #[test]
    fn spawn_error_restores_once_and_exits_1() {
        let _lock = test_lock();
        let pty = PtyPair::open();
        let before = termios_of(pty.slave_fd());
        let mut terminal = Terminal::from_fds(pty.slave_fd(), pty.slave_fd());
        terminal.setup().unwrap();
        let err = terminal
            .drive(Command::new("tmux-goto-missing-binary"))
            .unwrap_err();
        assert!(matches!(err, TmuxError::Spawn(_)), "{err}");
        assert_eq!(err.exit_code(), 1);
        assert!(same_termios(&termios_of(pty.slave_fd()), &before));
        assert!(!terminal.is_raw());
        drop(terminal);
        let data = pty.read_master();
        assert_eq!(count(&data, b"\x1b[?1049h"), 1);
        assert_eq!(count(&data, b"\x1b[?1049l"), 1);
    }

    #[test]
    fn invalid_utf8_kills_a_child_that_ignores_sigterm() {
        let _lock = test_lock();
        let dir = TempDir::new();
        let ready = dir.path().join("ready");
        let pty = PtyPair::open();
        let before = termios_of(pty.slave_fd());
        let mut terminal = Terminal::from_fds(pty.slave_fd(), pty.slave_fd());
        terminal.setup().unwrap();
        let script = format!(
            "import os, signal, sys, time\nsignal.signal(signal.SIGTERM, signal.SIG_IGN)\nopen({:?}, 'w').write(str(os.getpid()))\nsys.stdout.buffer.write(b'\\xff')\nsys.stdout.buffer.flush()\ntime.sleep(15)\n",
            ready
        );
        let started = Instant::now();
        let err = terminal.drive(python(&script)).unwrap_err();
        assert!(elapsed_at_least(started, 200), "{:?}", started.elapsed());
        assert!(matches!(err, TmuxError::Failed(ref message) if message.contains("stdout")));
        assert_eq!(err.exit_code(), 1);
        assert!(same_termios(&termios_of(pty.slave_fd()), &before));
        assert_reaped(read_pid(&ready));
        assert_eq!(terminal.finish(true), 1);
        drop(terminal);
        let data = pty.read_master();
        assert_eq!(count(&data, b"\x1b[?1049l"), 1);
    }

    fn elapsed_at_least(started: Instant, millis: u64) -> bool {
        started.elapsed() >= Duration::from_millis(millis)
    }

    #[test]
    fn child_exit_wakes_handoff_without_output_pipes() {
        let _lock = test_lock();
        let pty = PtyPair::open();
        let mut terminal = Terminal::from_fds(pty.slave_fd(), pty.slave_fd());
        terminal.setup().unwrap();
        pty.wait_for_bytes(b"\x1b[?1049h");
        terminal.begin_handoff();
        terminal.state.drain_signal_pipe();
        let status = Command::new("/usr/bin/true")
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .status()
            .unwrap();
        assert!(status.success());
        let ready = terminal.wait(&[], IDLE_WAIT).unwrap();
        assert!(ready.signal, "child exit did not wake the signal pipe");
        let poll = terminal.poll_input(&[]).unwrap();
        assert!(poll.quit.is_none());
        assert!(!poll.redraw);
        assert_eq!(terminal.finish(false), 0);
    }

    #[test]
    fn successful_command_returns_output_and_normal_exit_restores_once() {
        let _lock = test_lock();
        let pty = PtyPair::open();
        let before = termios_of(pty.slave_fd());
        let mut terminal = Terminal::from_fds(pty.slave_fd(), pty.slave_fd());
        terminal.setup().unwrap();
        let output = terminal
            .drive(python(
                "import sys\nsys.stdout.write('out-text\\n')\nsys.stderr.write('err-text\\n')\nsys.exit(4)\n",
            ))
            .unwrap();
        assert_eq!(output.code(), 4);
        assert!(!output.success());
        assert_eq!(output.stdout, "out-text\n");
        assert_eq!(output.stderr, "err-text\n");
        assert!(terminal.is_raw());
        let second = terminal.drive(Command::new("/usr/bin/true")).unwrap();
        assert!(second.success());
        assert_eq!(second.stdout, "");
        let large = terminal
            .drive(python(
                "import sys\nsys.stdout.buffer.write(b'o'*200000)\nsys.stderr.buffer.write(b'e'*200000)\n",
            ))
            .unwrap();
        assert!(large.success());
        assert_eq!(large.stdout.len(), 200_000);
        assert!(large.stdout.bytes().all(|byte| byte == b'o'));
        assert_eq!(large.stderr.len(), 200_000);
        assert!(large.stderr.bytes().all(|byte| byte == b'e'));
        assert!(terminal.is_raw());
        assert_eq!(terminal.finish(false), 0);
        assert!(same_termios(&termios_of(pty.slave_fd()), &before));
        drop(terminal);
        let data = pty.read_master();
        assert_eq!(count(&data, b"\x1b[?1049h"), 1);
        assert_eq!(count(&data, b"\x1b[?1049l"), 1);
    }

    #[test]
    fn queued_keys_and_mouse_keep_order_until_the_request_finishes() {
        let _lock = test_lock();
        let dir = TempDir::new();
        let ready = dir.path().join("ready");
        let go = dir.path().join("go");
        let pty = PtyPair::open();
        let mut terminal = Terminal::from_fds(pty.slave_fd(), pty.slave_fd());
        terminal.setup().unwrap();
        let script = format!(
            "import os, sys, time\nopen(sys.argv[1], 'w').write(str(os.getpid()))\nwhile not os.path.exists(sys.argv[2]):\n    time.sleep(0.01)\n"
        );
        let mut command = python(&script);
        command.arg(&ready).arg(&go);
        let ready_watcher = ready.clone();
        let go_watcher = go.clone();
        let master_fd = pty.master_fd();
        let watcher = thread::spawn(move || {
            if !wait_for_file(&ready_watcher) {
                return;
            }
            let bytes = b"j\x1b[<0;4;5Mk";
            unsafe {
                libc::write(
                    master_fd,
                    bytes.as_ptr() as *const libc::c_void,
                    bytes.len(),
                );
            }
            File::create(&go_watcher).unwrap();
        });
        let mut applied = 0;
        let output = terminal.drive(command).unwrap();
        watcher.join().unwrap();
        assert!(output.success());
        assert_eq!(applied, 0);
        assert_eq!(
            terminal.take_pending(),
            vec![
                Event::Key(Key::new("j")),
                Event::Mouse(Mouse {
                    button: 0,
                    column: 4,
                    row: 5,
                    released: false,
                }),
                Event::Key(Key::new("k")),
            ]
        );
        applied += 3;
        assert_eq!(applied, 3);
        assert_reaped(read_pid(&ready));
        terminal.finish(false);
    }

    #[test]
    fn child_wait_uses_the_same_decoder() {
        let _lock = test_lock();
        let pty = PtyPair::open();
        let mut terminal = Terminal::from_fds(pty.slave_fd(), pty.slave_fd());
        terminal.setup().unwrap();
        write_master(pty.master_fd(), b"\x1b[");
        let poll = terminal.poll_input(&[]).unwrap();
        assert!(poll.events.is_empty());
        assert!(terminal.input_pending());
        write_master(pty.master_fd(), b"A");
        let output = terminal.drive(Command::new("/usr/bin/true")).unwrap();
        assert!(output.success());
        assert_eq!(terminal.take_pending(), vec![Event::Key(Key::new("up"))]);
        assert!(!terminal.input_pending());
        terminal.finish(false);
    }

    #[test]
    fn child_output_does_not_resolve_idle_before_50ms() {
        let _lock = test_lock();
        let pty = PtyPair::open();
        let mut terminal = Terminal::from_fds(pty.slave_fd(), pty.slave_fd());
        terminal.setup().unwrap();
        write_master(pty.master_fd(), b"\x1b");
        let output = terminal
            .drive(python(
                "import sys, time\nsys.stdout.buffer.write(b'x')\nsys.stdout.buffer.flush()\ntime.sleep(0.25)\n",
            ))
            .unwrap();
        assert_eq!(output.stdout, "x");
        assert_eq!(terminal.take_pending(), vec![Event::Key(Key::new("esc"))]);
        let delays = terminal.idle_resolve_delays();
        assert!(!delays.is_empty());
        assert!(
            delays
                .iter()
                .all(|delay| *delay >= Duration::from_millis(45)),
            "{delays:?}"
        );
        terminal.finish(false);
    }

    #[test]
    fn queued_input_is_read_after_the_wait_budget_expires() {
        let _lock = test_lock();
        let pty = PtyPair::open();
        let mut terminal = Terminal::from_fds(pty.slave_fd(), pty.slave_fd());
        terminal.setup().unwrap();
        write_master(pty.master_fd(), b"\x1b");
        assert!(terminal.poll_input(&[]).unwrap().events.is_empty());
        assert!(terminal.input_pending());
        terminal.state.last_input = Some(Instant::now() - IDLE_WAIT);
        write_master(pty.master_fd(), b"[A");
        let poll = terminal
            .state
            .poll_for(&[], Duration::from_nanos(1))
            .unwrap();
        assert_eq!(poll.events, vec![Event::Key(Key::new("up"))]);
        assert!(terminal.idle_resolve_delays().is_empty());
        assert!(!terminal.input_pending());
        terminal.finish(false);
    }

    #[test]
    fn extra_fd_wake_does_not_resolve_idle_early() {
        let _lock = test_lock();
        let pty = PtyPair::open();
        let mut terminal = Terminal::from_fds(pty.slave_fd(), pty.slave_fd());
        terminal.setup().unwrap();
        let mut pipes = [0; 2];
        assert_eq!(unsafe { libc::pipe(pipes.as_mut_ptr()) }, 0);
        let read_fd = unsafe { OwnedFd::from_raw_fd(pipes[0]) };
        let write_fd = unsafe { OwnedFd::from_raw_fd(pipes[1]) };
        set_nonblocking(read_fd.as_raw_fd()).unwrap();
        assert_eq!(
            unsafe {
                libc::write(
                    write_fd.as_raw_fd(),
                    b"z".as_ptr() as *const libc::c_void,
                    1,
                )
            },
            1
        );
        terminal.state.input_age_override = Some(IDLE_WAIT - Duration::from_nanos(1));
        write_master(pty.master_fd(), b"\x1b");
        let poll = terminal.poll_input(&[read_fd.as_raw_fd()]).unwrap();
        assert!(poll.events.is_empty());
        assert!(poll.extra_ready);
        assert!(terminal.input_pending());
        assert!(terminal.idle_resolve_delays().is_empty());
        let mut buf = [0u8; 4];
        assert!(
            unsafe {
                libc::read(
                    read_fd.as_raw_fd(),
                    buf.as_mut_ptr() as *mut libc::c_void,
                    buf.len(),
                )
            } > 0
        );
        terminal.state.last_input = Some(Instant::now() - IDLE_WAIT);
        terminal.state.input_age_override = Some(IDLE_WAIT);
        let poll = terminal.poll_input(&[]).unwrap();
        assert_eq!(poll.events, vec![Event::Key(Key::new("esc"))]);
        assert_eq!(terminal.idle_resolve_delays(), &[IDLE_WAIT]);
        terminal.finish(false);
    }

    #[test]
    fn wait_is_capped_at_50ms() {
        let _lock = test_lock();
        let pty = PtyPair::open();
        let mut terminal = Terminal::from_fds(pty.slave_fd(), pty.slave_fd());
        terminal.setup().unwrap();
        let ready = terminal.wait(&[], Duration::from_secs(5)).unwrap();
        assert!(ready.timed_out);
        // The scheduler can resume us late; inspect the timeout given to select.
        let timeouts = &terminal.state.wait_timeouts;
        assert!(!timeouts.is_empty());
        assert!(timeouts.iter().all(|timeout| *timeout <= IDLE_WAIT));
        assert!(terminal.idle_resolve_delays().is_empty());
        terminal.finish(false);
    }

    #[test]
    fn sigwinch_requests_redraw_and_is_not_a_quit() {
        let _lock = test_lock();
        let dir = TempDir::new();
        let ready = dir.path().join("ready");
        let go = dir.path().join("go");
        let pty = PtyPair::open();
        let before = termios_of(pty.slave_fd());
        let mut terminal = Terminal::from_fds(pty.slave_fd(), pty.slave_fd());
        terminal.setup().unwrap();
        let script = format!(
            "import os, sys, time\nopen(sys.argv[1], 'w').write(str(os.getpid()))\nwhile not os.path.exists(sys.argv[2]):\n    time.sleep(0.01)\n"
        );
        let mut command = python(&script);
        command.arg(&ready).arg(&go);
        let ready_watcher = ready.clone();
        let go_watcher = go.clone();
        let watcher = thread::spawn(move || {
            if wait_for_file(&ready_watcher) {
                unsafe { libc::kill(std::process::id() as i32, libc::SIGWINCH) };
                File::create(&go_watcher).unwrap();
            }
        });
        let output = terminal.drive(command).unwrap();
        watcher.join().unwrap();
        assert!(output.success());
        assert!(terminal.take_redraw());
        assert!(terminal.is_raw());
        assert!(!same_termios(&termios_of(pty.slave_fd()), &before));
        assert_reaped(read_pid(&ready));
        assert_eq!(terminal.finish(false), 0);
        assert!(same_termios(&termios_of(pty.slave_fd()), &before));
    }

    #[test]
    fn repeated_signals_keep_quit_and_resize() {
        let _lock = test_lock();
        let pty = PtyPair::open();
        let mut terminal = Terminal::from_fds(pty.slave_fd(), pty.slave_fd());
        terminal.setup().unwrap();
        for _ in 0..20 {
            unsafe {
                assert_eq!(libc::raise(libc::SIGWINCH), 0);
                assert_eq!(libc::raise(libc::SIGINT), 0);
            }
        }
        let poll = terminal.poll_input(&[]).unwrap();
        assert_eq!(poll.quit, Some(Quit::Interrupt));
        assert!(poll.redraw);
        assert_eq!(terminal.finish(false), 0);
        drop(terminal);
        let data = pty.read_master();
        assert_eq!(count(&data, b"\x1b[?1049l"), 1);
    }

    #[test]
    fn saturated_pipe_keeps_quit_and_resize() {
        let _lock = test_lock();
        let pty = PtyPair::open();
        let mut terminal = Terminal::from_fds(pty.slave_fd(), pty.slave_fd());
        terminal.setup().unwrap();
        let write_fd = terminal.signal_pipe().unwrap().1;
        let buf = [1u8; 4096];
        loop {
            let n =
                unsafe { libc::write(write_fd, buf.as_ptr() as *const libc::c_void, buf.len()) };
            if n < 0 {
                let err = io::Error::last_os_error();
                assert_eq!(err.kind(), io::ErrorKind::WouldBlock);
                break;
            }
        }
        // raise returns after this thread's handler has run. A process-wide
        // kill can still be pending when the already-readable pipe wakes us.
        unsafe {
            let errno = errno_location();
            let saved = *errno;
            *errno = libc::EDOM;
            handle_child(libc::SIGCHLD);
            let after = *errno;
            *errno = saved;
            assert_eq!(after, libc::EDOM, "signal handler changed errno");
        }
        unsafe {
            assert_eq!(libc::raise(libc::SIGWINCH), 0);
            assert_eq!(libc::raise(libc::SIGINT), 0);
        }
        let poll = terminal.poll_input(&[]).unwrap();
        assert_eq!(poll.quit, Some(Quit::Interrupt));
        assert!(poll.redraw);
        assert_eq!(terminal.finish(false), 0);
        drop(terminal);
        let data = pty.read_master();
        assert_eq!(count(&data, b"\x1b[?1049h"), 1);
        assert_eq!(count(&data, b"\x1b[?1049l"), 1);
    }

    #[test]
    fn handoff_stops_stdin_and_children_inherit_sighup_ignore() {
        let _lock = test_lock();
        let pty = PtyPair::open();
        let before = termios_of(pty.slave_fd());
        let previous_hup = handler_bits(libc::SIGHUP);
        let mut terminal = Terminal::from_fds(pty.slave_fd(), pty.slave_fd());
        terminal.setup().unwrap();
        terminal.write("LAST_PICKER_FRAME");
        terminal.begin_handoff();
        assert!(same_termios(&termios_of(pty.slave_fd()), &before));
        assert!(!terminal.is_raw());
        let pending = pty.read_master();
        assert!(contains(&pending, b"LAST_PICKER_FRAME"));
        assert_eq!(
            count(&pending, b"\x1b[?1049l"),
            0,
            "handoff cleared the frame"
        );
        assert!(contains(&pending, b"\x1b[?1000l"));
        assert!(contains(&pending, b"\x1b[?1006l"));
        assert_eq!(handler_bits(libc::SIGHUP), libc::SIG_IGN as usize);
        write_master(pty.master_fd(), b"\x03");
        unsafe { libc::kill(std::process::id() as i32, libc::SIGHUP) };
        let output = terminal
            .drive(python(
                "import signal, sys\nhandler = signal.getsignal(signal.SIGHUP)\nsys.stdout.write('ign\\n' if handler == signal.SIG_IGN else 'no\\n')\n",
            ))
            .unwrap();
        assert!(output.success(), "{}", output.stderr);
        assert_eq!(output.stdout, "ign\n");
        assert_eq!(terminal.finish(false), 0);
        assert_eq!(handler_bits(libc::SIGHUP), previous_hup);
        drop(terminal);
        let data = pty.read_master();
        assert_eq!(count(&data, b"\x1b[?1049l"), 1);
        assert_eq!(count(&data, b"\x1b[?1049h"), 1);
    }

    #[test]
    fn handoff_spawn_error_restores_the_screen_once() {
        let _lock = test_lock();
        let pty = PtyPair::open();
        let before = termios_of(pty.slave_fd());
        let mut terminal = Terminal::from_fds(pty.slave_fd(), pty.slave_fd());
        terminal.setup().unwrap();
        pty.wait_for_bytes(b"\x1b[?1049h");
        terminal.begin_handoff();
        let err = terminal
            .drive(Command::new("tmux-goto-missing-binary"))
            .unwrap_err();
        assert!(matches!(err, TmuxError::Spawn(_)));
        assert!(same_termios(&termios_of(pty.slave_fd()), &before));
        assert_eq!(terminal.finish(true), 1);
        drop(terminal);
        let data = pty.read_master();
        assert_eq!(count(&data, b"\x1b[?1049l"), 1);
        assert_eq!(count(&data, b"\x1b[?1049h"), 1);
    }

    #[test]
    fn ui_run_returns_stdout_stderr_and_status() {
        if std::env::var_os("TMUX_GOTO_FAKE_TMUX").is_some() {
            fake_tmux_check();
            return;
        }
        let _lock = test_lock();
        let dir = TempDir::new();
        let script = dir.path().join("tmux");
        std::fs::write(
            &script,
            "#!/bin/sh\nif [ \"$3\" = \"fail\" ]; then\n  printf 'boom\\n' >&2\n  exit 2\nfi\nprintf '%s\\n' \"$@\"\nprintf 'err-line\\n' >&2\nexit 0\n",
        )
        .unwrap();
        let mut permissions = std::fs::metadata(&script).unwrap().permissions();
        permissions.set_mode(0o755);
        std::fs::set_permissions(&script, permissions).unwrap();
        let name = std::thread::current()
            .name()
            .expect("cargo names the test thread")
            .to_string();
        let output = Command::new(std::env::current_exe().unwrap())
            .arg(&name)
            .arg("--exact")
            .env("TMUX_GOTO_FAKE_TMUX", "1")
            .env("PATH", dir.path())
            .env_remove("TMUX")
            .env_remove("TMUX_PANE")
            .output()
            .unwrap();
        let stdout = String::from_utf8_lossy(&output.stdout);
        let stderr = String::from_utf8_lossy(&output.stderr);
        assert!(
            output.status.success() && stdout.contains("1 passed"),
            "status: {:?}\nstdout:\n{stdout}\nstderr:\n{stderr}",
            output.status
        );
    }

    fn fake_tmux_check() {
        let _lock = test_lock();
        let pty = PtyPair::open();
        let before = termios_of(pty.slave_fd());
        let mut terminal = Terminal::from_fds(pty.slave_fd(), pty.slave_fd());
        terminal.setup().unwrap();
        let ok = tmux::run(
            "/tmp/tmux-goto-fake.sock",
            ["display-message", "-p", "hello"],
        )
        .unwrap();
        assert_eq!(ok.code(), 0);
        assert!(ok.stdout.lines().any(|line| line == "-S"), "{}", ok.stdout);
        assert!(ok.stdout.contains("hello"), "{}", ok.stdout);
        assert_eq!(ok.stderr, "err-line\n");
        assert!(terminal.is_raw());
        let failed = tmux::run("/tmp/tmux-goto-fake.sock", ["fail"]).unwrap();
        assert_eq!(failed.code(), 2);
        assert_eq!(failed.stderr, "boom\n");
        assert!(terminal.is_raw());
        assert_eq!(terminal.finish(false), 0);
        assert!(same_termios(&termios_of(pty.slave_fd()), &before));
        drop(terminal);
        let data = pty.read_master();
        assert_eq!(count(&data, b"\x1b[?1049l"), 1);
    }
}
