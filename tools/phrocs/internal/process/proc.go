package process

import (
	"bytes"
	"fmt"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"strings"
	"sync"
	"sync/atomic"
	"syscall"
	"time"

	tea "charm.land/bubbletea/v2"
	"github.com/charmbracelet/x/ansi"
	"github.com/charmbracelet/x/vt"
	"github.com/creack/pty"
	gops "github.com/shirou/gopsutil/v4/process"

	"github.com/posthog/posthog/phrocs/internal/config"
)

const metricsSampleInterval = 1 * time.Second
const cpuBaselineMaxAge = 10 * time.Second
const flushInterval = 16 * time.Millisecond
const stopGracePeriod = 3 * time.Second
const defaultShell = "/bin/bash"

// Autorestart backoff: when a proc with autorestart crashes, it's restarted
// after an exponential delay that grows with each consecutive rapid crash, so a
// crash-looping proc backs off instead of thrashing. After maxRestartAttempts
// consecutive crashes the proc is left dead and must be restarted manually. A
// proc that stays up longer than restartStableRunTime is considered healthy, so
// its next crash starts the count (and backoff) over from scratch.
const restartStableRunTime = 60 * time.Second

// Effectively constants, but var so tests can shrink the timings and cap.
var (
	restartBackoffBase = 1 * time.Second
	restartBackoffMax  = 30 * time.Second
	maxRestartAttempts = 10
)

type Status int

const (
	StatusPending Status = iota
	StatusRunning
	StatusStopped
	StatusDone
	StatusCrashed
	StatusStandby // in registry but not loaded — config stub only
)

func (s Status) String() string {
	switch s {
	case StatusPending:
		return "pending"
	case StatusRunning:
		return "running"
	case StatusStopped:
		return "stopped"
	case StatusDone:
		return "done"
	case StatusCrashed:
		return "crashed"
	case StatusStandby:
		return "standby"
	default:
		return "unknown"
	}
}

type StatusMsg struct {
	Name   string
	Status Status
}

// Notification that a process has new output; the TUI should refresh.
type OutputMsg struct {
	Name string
}

// Requests the TUI to focus a specific process by name.
type FocusMsg struct {
	Name string
}

// Sent after metrics are sampled so the TUI can refresh the info panel.
type MetricsMsg struct{}

// Metrics holds the most recent sampled resource usage for a process tree.
type Metrics struct {
	MemRSSMB   float64   `json:"mem_rss_mb"`
	PeakMemMB  float64   `json:"peak_mem_rss_mb"`
	CPUPercent float64   `json:"cpu_percent"`
	CPUTimeS   float64   `json:"cpu_time_s"`
	Threads    int32     `json:"thread_count"`
	Children   int       `json:"child_process_count"`
	FDs        int32     `json:"fd_count"`
	SampledAt  time.Time `json:"last_sampled_at"`

	cpuKnown bool
	cpuByPID map[int32]float64
}

// Snapshot is a point-in-time view of a process suitable for serialization.
type Snapshot struct {
	Name   string `json:"process"`
	Status string `json:"status"`
	PID    int    `json:"pid"`
	Ready  bool   `json:"ready"`
	// Without a ready pattern a process counts as ready as soon as it runs.
	HasReadyCheck bool `json:"has_ready_check"`
	ExitCode      *int `json:"exit_code"`

	StartedAt        time.Time  `json:"started_at"`
	ReadyAt          *time.Time `json:"ready_at,omitempty"`
	StartupDurationS *float64   `json:"startup_duration_s,omitempty"`

	MemRSSMB          *float64   `json:"mem_rss_mb"`
	PeakMemRSSMB      *float64   `json:"peak_mem_rss_mb"`
	CPUPercent        *float64   `json:"cpu_percent"`
	CPUTimeS          *float64   `json:"cpu_time_s"`
	ThreadCount       *int32     `json:"thread_count"`
	ChildProcessCount *int       `json:"child_process_count"`
	FDCount           *int32     `json:"fd_count"`
	LastSampledAt     *time.Time `json:"last_sampled_at"`
}

// Represents a single managed subprocess
type Process struct {
	Name         string
	Cfg          config.ProcConfig
	shellBin     string // shell binary for running shell commands
	readyPattern *regexp.Regexp
	maxLines     int
	logDir       string // if non-empty, raw PTY output is teed to <logDir>/<Name>.log
	status       Status
	cmd          *exec.Cmd

	mu        sync.Mutex
	emulator  *vt.SafeEmulator // virtual terminal emulator for output
	history   []string         // rendered lines moved out of the emulator scrollback, oldest first
	ptmx      *os.File         // pty master; nil when using pipes
	stdinPipe *os.File         // write end of stdin pipe; nil when using PTY
	hasPrompt bool             // true when last PTY output had no trailing \n (likely waiting for input)
	unread    bool             // true when new output arrived since the last MarkRead call
	waitDone  chan struct{}    // closed by the goroutine that calls cmd.Wait()
	logFile   *os.File         // nil when file logging disabled or file couldn't be opened

	startedAt      time.Time
	readyAt        time.Time
	exitCode       *int
	metrics        *Metrics
	metricsEnabled atomic.Bool
	sampleMu       sync.Mutex

	restartCount int  // consecutive rapid autorestarts since the last healthy run
	startGen     int  // incremented by every start, so a spawn can tell that a newer start replaced it
	awaitingDeps bool // pending, but not spawned until its depends_on processes are ready
}

// SetLogDir enables per-process log file teeing. When non-empty, Start opens
// <dir>/<Name>.log (truncated) and readLoop writes raw PTY bytes to it alongside
// the in-memory scrollback. Empty string disables file logging (the default).
func (p *Process) SetLogDir(dir string) {
	p.mu.Lock()
	defer p.mu.Unlock()
	p.logDir = dir
}

func NewProcess(name string, cfg config.ProcConfig, scrollback int, globalShell string) *Process {
	shell := globalShell
	if shell == "" {
		shell = defaultShell
	}
	p := &Process{
		Name:     name,
		Cfg:      cfg,
		shellBin: shell,
		maxLines: scrollback,
		status:   StatusStopped,
	}
	p.emulator = p.newEmulator(80, 24)
	if cfg.ReadyPattern != "" {
		if re, err := regexp.Compile(cfg.ReadyPattern); err == nil {
			p.readyPattern = re
		}
	}
	return p
}

// NewStandbyProcess creates a lightweight config-only process placeholder.
// It has StatusStandby, no PTY, and no emulator — just enough to appear in the
// sidebar and be promoted to a real process via Manager.Add when the user starts it.
func NewStandbyProcess(name string, cfg config.ProcConfig) *Process {
	return &Process{
		Name:   name,
		Cfg:    cfg,
		status: StatusStandby,
	}
}

// IsStandby reports whether this process is a registry-only placeholder.
func (p *Process) IsStandby() bool {
	return p.Status().IsStandby()
}

func (p *Process) Status() Status {
	p.mu.Lock()
	defer p.mu.Unlock()
	return p.status
}

func (s Status) IsRunning() bool {
	return s == StatusRunning || s == StatusPending
}

func (s Status) IsStandby() bool {
	return s == StatusStandby
}

// IsRunning reports whether the process has a child that is starting or running.
// A process that waits on its dependencies shows as pending but has no child, so
// a manual start can still reach it.
func (p *Process) IsRunning() bool {
	p.mu.Lock()
	defer p.mu.Unlock()
	return p.status.IsRunning() && !p.awaitingDeps
}

func (p *Process) SetMetricsEnabled(on bool) {
	p.metricsEnabled.Store(on)
}

// CPUPercent returns the most recently sampled CPU usage, or 0 if not yet sampled.
func (p *Process) CPUPercent() float64 {
	p.mu.Lock()
	defer p.mu.Unlock()
	if p.metrics == nil {
		return 0
	}
	return p.metrics.CPUPercent
}

// MemRSSMB returns the most recently sampled RSS in MB, or 0 if not yet sampled.
func (p *Process) MemRSSMB() float64 {
	p.mu.Lock()
	defer p.mu.Unlock()
	if p.metrics == nil {
		return 0
	}
	return p.metrics.MemRSSMB
}

// HasPrompt returns true when the last PTY output was a partial line
// (no trailing \n), indicating the process is likely waiting for input.
// This works for both line-based prompts ("Enter name: ") and TUI
// frameworks like Ink that end render frames with escape codes.
func (p *Process) HasPrompt() bool {
	p.mu.Lock()
	defer p.mu.Unlock()
	return p.hasPrompt
}

// Unread returns true when new output has arrived since the last MarkRead call.
func (p *Process) Unread() bool {
	p.mu.Lock()
	defer p.mu.Unlock()
	return p.unread
}

// MarkRead clears the unread flag, indicating the user has seen the output.
func (p *Process) MarkRead() {
	p.mu.Lock()
	defer p.mu.Unlock()
	p.unread = false
}

func (p *Process) Lines() []string {
	p.mu.Lock()
	defer p.mu.Unlock()
	if p.emulator == nil {
		return nil
	}
	p.drainScrollbackLocked()
	result := make([]string, len(p.history), len(p.history)+p.emulator.Height())
	copy(result, p.history)
	screen := p.emulator.Render()
	screenLines := strings.Split(screen, "\n")
	for i, line := range screenLines {
		screenLines[i] = trimRowPadding(line)
	}
	// The VT screen buffer always has height rows; trim trailing blank rows
	// so unused screen space doesn't inflate the line count.
	for len(screenLines) > 0 && screenLines[len(screenLines)-1] == "" {
		screenLines = screenLines[:len(screenLines)-1]
	}
	result = append(result, screenLines...)
	return result
}

// drainScrollbackLocked renders each scrolled-off line once. Caller holds p.mu.
func (p *Process) drainScrollbackLocked() {
	sb := p.emulator.Scrollback()
	if sb == nil || sb.Len() == 0 {
		return
	}
	for i := range sb.Len() {
		p.history = append(p.history, trimRowPadding(sb.Line(i).Render()))
	}
	p.emulator.ClearScrollback()
	if p.maxLines > 0 && len(p.history) > p.maxLines {
		p.history = p.history[len(p.history)-p.maxLines:]
	}
}

// The emulator pads every rendered row with spaces to the terminal width.
func trimRowPadding(line string) string {
	return strings.TrimRight(line, " ")
}

func (p *Process) newEmulator(w, h int) *vt.SafeEmulator {
	em := vt.NewSafeEmulator(w, h)
	em.SetScrollbackSize(p.maxLines)
	// ED 3 in the emulator cannot reach lines already in p.history. Returning
	// false lets the default handler run too. Writes to the emulator hold p.mu.
	em.RegisterCsiHandler('J', func(params ansi.Params) bool {
		if n, _, _ := params.Param(0, 0); n == 3 && !em.Emulator.IsAltScreen() {
			p.history = nil
		}
		return false
	})
	return em
}

// resetEmulatorLocked replaces the emulator with a fresh instance at the given
// dimensions. Must be called with p.mu held.
func (p *Process) resetEmulatorLocked(w, h int) {
	p.emulator = p.newEmulator(w, h)
	p.history = nil
}

// ClearLines empties the scrollback buffer and active screen.
func (p *Process) ClearLines() {
	p.mu.Lock()
	defer p.mu.Unlock()
	if p.emulator != nil {
		w, h := p.emulator.Width(), p.emulator.Height()
		p.resetEmulatorLocked(w, h)
	}
}

// AppendLine injects a line into the buffer without a real subprocess (for tests).
func (p *Process) AppendLine(line string) {
	p.mu.Lock()
	defer p.mu.Unlock()
	if p.emulator != nil {
		_, _ = p.emulator.Write([]byte(line + "\n"))
	}
}

func ptr[T any](v T) *T { return &v }

// Returns a consistent point-in-time view of the process.
// If the process is running, metrics are sampled on the spot.
func (p *Process) Snapshot() Snapshot {
	return Snapshots([]*Process{p})[0]
}

func Snapshots(procs []*Process) []Snapshot {
	var tree processTree
	for _, p := range procs {
		if p.IsRunning() {
			tree = loadProcessTree()
			break
		}
	}
	snaps := make([]Snapshot, len(procs))
	for i, p := range procs {
		p.sampleMetrics(tree)
		snaps[i] = p.LastSnapshot()
	}
	return snaps
}

// LastSnapshot skips the host process table read, so the TUI update loop can call it.
func (p *Process) LastSnapshot() Snapshot {
	p.mu.Lock()
	defer p.mu.Unlock()

	snap := Snapshot{
		Name:          p.Name,
		Status:        p.status.String(),
		Ready:         p.status == StatusRunning,
		HasReadyCheck: p.readyPattern != nil,
	}
	if p.cmd != nil && p.cmd.Process != nil {
		snap.ExitCode = p.exitCode
		snap.StartedAt = p.startedAt
		snap.PID = p.cmd.Process.Pid
	}
	if !p.readyAt.IsZero() {
		snap.ReadyAt = ptr(p.readyAt)
		snap.StartupDurationS = ptr(p.readyAt.Sub(p.startedAt).Seconds())
	}
	if m := p.metrics; m != nil {
		snap.MemRSSMB = ptr(m.MemRSSMB)
		snap.PeakMemRSSMB = ptr(m.PeakMemMB)
		if m.cpuKnown {
			snap.CPUPercent = ptr(m.CPUPercent)
		}
		snap.CPUTimeS = ptr(m.CPUTimeS)
		snap.ThreadCount = ptr(m.Threads)
		snap.ChildProcessCount = ptr(m.Children)
		snap.FDCount = ptr(m.FDs)
		snap.LastSampledAt = ptr(m.SampledAt)
	}
	return snap
}

// cpuPercentSince is false without a recent baseline. Per-PID times keep an
// exited child from cancelling out the CPU the rest of the tree used.
func cpuPercentSince(prev map[int32]float64, prevAt time.Time, cur map[int32]float64, now time.Time) (float64, bool) {
	elapsed := now.Sub(prevAt).Seconds()
	if prevAt.IsZero() || elapsed <= 0 || now.Sub(prevAt) > cpuBaselineMaxAge {
		return 0, false
	}
	var used float64
	for pid, cpu := range cur {
		if before, ok := prev[pid]; ok {
			used += max(0, cpu-before)
		} else {
			used += cpu
		}
	}
	return used / elapsed * 100, true
}

// sampleMetrics collects resource usage for the process tree and stores it.
func (p *Process) sampleMetrics(tree processTree) {
	// The sampler loop and an IPC status request may sample concurrently.
	p.sampleMu.Lock()
	defer p.sampleMu.Unlock()

	p.mu.Lock()
	pid := 0
	if p.cmd != nil && p.cmd.Process != nil {
		pid = p.cmd.Process.Pid
	}
	st := p.status
	p.mu.Unlock()

	if pid == 0 || !st.IsRunning() {
		return
	}

	ps, err := gops.NewProcess(int32(pid))
	if err != nil {
		return
	}

	all := tree.withDescendants(ps)

	var rssBytes uint64
	var cpuTime float64
	cpuByPID := make(map[int32]float64, len(all))
	var threads, fds int32
	for _, proc := range all {
		if mem, err := proc.MemoryInfo(); err == nil {
			rssBytes += mem.RSS
		}
		if ct, err := proc.Times(); err == nil {
			cpuTime += ct.User + ct.System
			cpuByPID[proc.Pid] = ct.User + ct.System
		}
		if t, err := proc.NumThreads(); err == nil {
			threads += t
		}
		if f, err := proc.NumFDs(); err == nil {
			fds += f
		}
	}

	rssMB := float64(rssBytes) / 1024 / 1024
	now := time.Now()

	p.mu.Lock()
	if p.metrics == nil {
		p.metrics = &Metrics{}
	}
	p.metrics.MemRSSMB = rssMB
	if rssMB > p.metrics.PeakMemMB {
		p.metrics.PeakMemMB = rssMB
	}
	p.metrics.CPUPercent, p.metrics.cpuKnown = cpuPercentSince(p.metrics.cpuByPID, p.metrics.SampledAt, cpuByPID, now)
	p.metrics.cpuByPID = cpuByPID
	p.metrics.CPUTimeS = cpuTime
	p.metrics.Threads = threads
	p.metrics.Children = len(all) - 1
	p.metrics.FDs = fds
	p.metrics.SampledAt = now
	p.mu.Unlock()
}

// buildEnv constructs the environment for the child process.
func (p *Process) buildEnv() []string {
	env := os.Environ()
	for k, v := range p.Cfg.Env {
		env = append(env, fmt.Sprintf("%s=%s", k, v))
	}
	return env
}

// buildCmd creates the exec.Cmd from either the shell or cmd config.
func (p *Process) buildCmd() *exec.Cmd {
	var cmd *exec.Cmd
	if len(p.Cfg.Cmd) > 0 {
		cmd = exec.Command(p.Cfg.Cmd[0], p.Cfg.Cmd[1:]...)
	} else {
		cmd = exec.Command(p.shellBin, "-c", p.Cfg.Shell)
	}
	cmd.Dir = p.Cfg.Cwd
	return cmd
}

type startKind int

const (
	startManual startKind = iota
	startAutoRestart
	// Spawns only if the process still waits on its dependencies, because a
	// manual start or a stop replaces the wait.
	startAfterDeps
)

func (p *Process) Start(send func(tea.Msg)) error {
	return p.startInternal(send, startManual)
}

// awaitDeps shows the process as pending before it spawns, so `phrocs wait`
// does not count it as ready while its dependencies start.
func (p *Process) awaitDeps(deps []*Process, send func(tea.Msg)) {
	p.mu.Lock()
	p.status = StatusPending
	p.awaitingDeps = true
	p.mu.Unlock()
	send(StatusMsg{Name: p.Name, Status: StatusPending})
	names := make([]string, len(deps))
	for i, d := range deps {
		names[i] = d.Name
	}
	p.writeNotice(fmt.Sprintf("[phrocs] waiting for %s to be ready\r\n", strings.Join(names, ", ")), send)
}

func (p *Process) isAwaitingDeps() bool {
	p.mu.Lock()
	defer p.mu.Unlock()
	return p.awaitingDeps
}

// startInternal starts the process. kind distinguishes a backoff-driven
// restart (which keeps the running crash count) from a manual start (which
// resets it — the user has presumably fixed whatever was crashing). Passing it
// as a parameter keeps the decision inside the same lock acquisition, avoiding a
// race with a concurrent manual start or stop.
func (p *Process) startInternal(send func(tea.Msg), kind startKind) error {
	p.mu.Lock()
	switch {
	case p.awaitingDeps:
		p.awaitingDeps = false
	// A second start while pending would orphan the first child and its ports.
	case kind == startAfterDeps || p.status.IsRunning():
		p.mu.Unlock()
		return nil
	}
	if kind != startAutoRestart {
		p.restartCount = 0
	}
	p.startGen++
	gen := p.startGen
	p.status = StatusPending
	// Preserve the current emulator dimensions (set by Resize) so the
	// child process sees the correct terminal size from the start.
	w, h := 80, 24
	if p.emulator != nil {
		w, h = p.emulator.Width(), p.emulator.Height()
	}
	p.resetEmulatorLocked(w, h)
	p.metrics = nil
	p.exitCode = nil
	p.startedAt = time.Now()
	p.readyAt = time.Time{}
	if p.stdinPipe != nil {
		_ = p.stdinPipe.Close()
		p.stdinPipe = nil
	}
	// Rotate the per-process log file: truncate on each start so the file
	// reflects the current run. Errors are best-effort; file logging is
	// advisory, the in-memory scrollback is the source of truth.
	if p.logFile != nil {
		_ = p.logFile.Close()
		p.logFile = nil
	}
	if p.logDir != "" {
		if err := os.MkdirAll(p.logDir, 0o755); err == nil {
			if f, err := os.OpenFile(
				filepath.Join(p.logDir, p.Name+".log"),
				os.O_CREATE|os.O_WRONLY|os.O_TRUNC,
				0o644,
			); err == nil {
				p.logFile = f
			}
		}
	}
	p.mu.Unlock()

	cmd := p.buildCmd()
	cmd.Env = p.buildEnv()

	ptmx, err := pty.Start(cmd)
	if err != nil {
		// pty.Start may have called cmd.Start, and an exec.Cmd cannot start twice.
		pipeCmd := p.buildCmd()
		pipeCmd.Env = cmd.Env
		if pipeErr := p.startWithPipe(pipeCmd, send, gen); pipeErr != nil {
			p.failStart(pipeErr, send, gen)
			return pipeErr
		}
		return nil
	}

	// Set the PTY size immediately so the child process sees the correct
	// terminal dimensions before it reads them (e.g. Ink/React TUIs that
	// center content based on process.stdout.columns).
	_ = pty.Setsize(ptmx, &pty.Winsize{Cols: uint16(w), Rows: uint16(h)})

	waitDone := make(chan struct{})

	p.mu.Lock()
	if p.startGen != gen {
		p.mu.Unlock()
		abandonChild(cmd, ptmx)
		return nil
	}
	p.cmd = cmd
	p.ptmx = ptmx
	p.waitDone = waitDone

	// Stop() was called while pty.Start was in progress
	if p.status == StatusStopped {
		p.killProcessGroup()
		if p.ptmx != nil {
			_ = p.ptmx.Close()
			p.ptmx = nil
		}
		p.mu.Unlock()
		send(StatusMsg{Name: p.Name, Status: StatusStopped})
		return nil
	}

	// Only set to running if proc has no ready pattern
	if p.readyPattern == nil {
		p.status = StatusRunning
	}
	currentStatus := p.status
	p.mu.Unlock()
	// Send initial status message
	send(StatusMsg{Name: p.Name, Status: currentStatus})

	outChannel := make(chan tea.Msg, 256)

	go func() {
		for msg := range outChannel {
			send(msg)
		}
	}()

	readDone := make(chan struct{})
	go func() {
		p.readLoop(ptmx, outChannel)
		close(readDone)
	}()

	go func() {
		exitErr := cmd.Wait()
		close(waitDone)

		// Close the pty master to unblock readLoop. A start that ran during
		// Stop's grace period owns p.ptmx by now, so only clear our own.
		p.mu.Lock()
		if p.ptmx == ptmx {
			p.ptmx = nil
		}
		p.mu.Unlock()
		_ = ptmx.Close()

		// Wait for readLoop to drain all buffered output before updating status
		<-readDone
		close(outChannel)
		p.handleExit(cmd, exitErr, send, gen)
	}()

	return nil
}

// startWithPipe is the fallback when PTY allocation fails. It uses a combined
// stdout/stderr pipe instead.
func (p *Process) startWithPipe(cmd *exec.Cmd, send func(tea.Msg), gen int) error {
	cmd.SysProcAttr = &syscall.SysProcAttr{Setpgid: true}

	stdinR, stdinW, err := os.Pipe()
	if err != nil {
		return fmt.Errorf("stdin pipe: %w", err)
	}
	cmd.Stdin = stdinR

	stdoutR, stdoutW, err := os.Pipe()
	if err != nil {
		_ = stdinR.Close()
		_ = stdinW.Close()
		return fmt.Errorf("stdout pipe: %w", err)
	}
	cmd.Stdout = stdoutW
	cmd.Stderr = stdoutW

	if err := cmd.Start(); err != nil {
		_ = stdinR.Close()
		_ = stdinW.Close()
		_ = stdoutR.Close()
		_ = stdoutW.Close()
		return fmt.Errorf("start: %w", err)
	}

	// Close write ends in the parent so reads get EOF when the child exits.
	_ = stdinR.Close()
	_ = stdoutW.Close()

	waitDone := make(chan struct{})

	p.mu.Lock()
	if p.startGen != gen {
		p.mu.Unlock()
		abandonChild(cmd, stdinW, stdoutR)
		return nil
	}
	p.cmd = cmd
	p.ptmx = nil
	p.stdinPipe = stdinW
	p.waitDone = waitDone

	if p.status == StatusStopped {
		p.killProcessGroup()
		_ = stdinW.Close()
		p.stdinPipe = nil
		p.mu.Unlock()
		_ = stdoutR.Close()
		send(StatusMsg{Name: p.Name, Status: StatusStopped})
		return nil
	}

	if p.readyPattern == nil {
		p.status = StatusRunning
	}
	currentStatus := p.status
	p.mu.Unlock()

	send(StatusMsg{Name: p.Name, Status: currentStatus})

	outChannel := make(chan tea.Msg, 256)

	go func() {
		for msg := range outChannel {
			send(msg)
		}
	}()

	readDone := make(chan struct{})
	go func() {
		p.readLoop(stdoutR, outChannel)
		close(readDone)
	}()

	go func() {
		exitErr := cmd.Wait()
		close(waitDone)

		_ = stdoutR.Close()

		<-readDone
		close(outChannel)
		p.handleExit(cmd, exitErr, send, gen)
	}()

	return nil
}

// failStart shows the spawn error in the output, because callers drop it.
func (p *Process) failStart(err error, send func(tea.Msg), gen int) {
	p.mu.Lock()
	if p.startGen != gen {
		p.mu.Unlock()
		return
	}
	if p.status == StatusPending {
		p.status = StatusCrashed
	}
	if p.logFile != nil {
		_ = p.logFile.Close()
		p.logFile = nil
	}
	finalStatus := p.status
	p.mu.Unlock()
	p.writeNotice(fmt.Sprintf("[phrocs] could not start %s: %v\r\n", p.Name, err), send)
	send(StatusMsg{Name: p.Name, Status: finalStatus})
}

// abandonChild kills a child that a newer Start replaced while it spawned.
func abandonChild(cmd *exec.Cmd, files ...*os.File) {
	_ = syscall.Kill(-cmd.Process.Pid, syscall.SIGKILL)
	for _, f := range files {
		_ = f.Close()
	}
	go func() { _ = cmd.Wait() }()
}

// handleExit updates process status after cmd.Wait returns and triggers
// autorestart if configured. Shared by PTY and pipe paths.
func (p *Process) handleExit(cmd *exec.Cmd, exitErr error, send func(tea.Msg), gen int) {
	st := StatusDone
	if exitErr != nil {
		st = StatusCrashed
	}
	p.mu.Lock()
	ranFor := time.Since(p.startedAt)
	if p.cmd == cmd && p.status != StatusStopped {
		p.status = st
		p.metrics = nil
		code := cmd.ProcessState.ExitCode()
		p.exitCode = &code
	}
	finalStatus := p.status
	shouldRestart := p.cmd == cmd && p.Cfg.Autorestart && st == StatusCrashed && finalStatus != StatusStopped
	var attempt int
	if shouldRestart {
		// A proc that stayed up long enough is treated as healthy, so a later
		// crash restarts the backoff from scratch rather than inheriting a
		// stale count from an earlier crash loop.
		if ranFor >= restartStableRunTime {
			p.restartCount = 0
		}
		p.restartCount++
		attempt = p.restartCount
	}
	// A newer start already closed this run's log file and opened its own.
	if p.startGen == gen && p.logFile != nil {
		_ = p.logFile.Close()
		p.logFile = nil
	}
	p.mu.Unlock()

	send(StatusMsg{Name: p.Name, Status: finalStatus})

	if shouldRestart {
		p.scheduleRestart(cmd, attempt, send)
	}
}

// scheduleRestart waits out the backoff for the given attempt and then restarts
// the process, unless the attempt cap has been hit or the process was stopped or
// manually restarted while we waited. Runs on the cmd.Wait goroutine, so the
// backoff sleep here doesn't block anything else.
func (p *Process) scheduleRestart(cmd *exec.Cmd, attempt int, send func(tea.Msg)) {
	if attempt > maxRestartAttempts {
		p.writeNotice(fmt.Sprintf(
			"\r\n[phrocs] %s keeps crashing — gave up after %d restarts. Fix it and restart manually.\r\n",
			p.Name, maxRestartAttempts), send)
		return
	}

	backoff := restartBackoffFor(attempt)
	p.writeNotice(fmt.Sprintf(
		"\r\n[phrocs] %s crashed — restarting in %s (attempt %d/%d)…\r\n",
		p.Name, backoff.Round(time.Second), attempt, maxRestartAttempts), send)
	time.Sleep(backoff)

	// Only restart if the proc is still in the crashed state we observed. Any
	// other status means something else took over the slot while we backed off
	// — a manual restart (StatusPending/StatusRunning) or a stop (StatusStopped)
	// — and restarting now would double-start it.
	p.mu.Lock()
	canRestart := p.cmd == cmd && p.status == StatusCrashed
	p.mu.Unlock()
	if !canRestart {
		return
	}

	_ = p.startInternal(send, startAutoRestart)
}

// restartBackoffFor returns the exponential backoff delay for a given 1-based
// restart attempt, capped at restartBackoffMax.
func restartBackoffFor(attempt int) time.Duration {
	if attempt < 1 {
		attempt = 1
	}
	backoff := restartBackoffBase
	for i := 1; i < attempt; i++ {
		backoff *= 2
		if backoff >= restartBackoffMax {
			return restartBackoffMax
		}
	}
	return backoff
}

// writeNotice injects a phrocs-generated line into the process's output buffer
// so the user sees autorestart activity inline with the proc's own logs.
func (p *Process) writeNotice(msg string, send func(tea.Msg)) {
	p.mu.Lock()
	if p.emulator != nil {
		_, _ = p.emulator.Write([]byte(msg))
	}
	p.unread = true
	p.mu.Unlock()
	send(OutputMsg{Name: p.Name})
}

// readLoop reads process output, feeds it through a VT terminal emulator,
// and sends OutputMsg to outChannel so the TUI can refresh.
// Pipeline: PTY → [reader goroutine] → chunkChannel → VT emulator → outChannel → TUI
func (p *Process) readLoop(r io.Reader, outChannel chan tea.Msg) {
	chunkChannel := make(chan []byte, 64)
	go func() {
		buf := make([]byte, 256*1024)
		for {
			n, err := r.Read(buf)
			if n > 0 {
				data := make([]byte, n)
				copy(data, buf[:n])
				chunkChannel <- data
			}
			if err != nil {
				close(chunkChannel)
				return
			}
		}
	}()

	flushTicker := time.NewTicker(flushInterval)
	defer flushTicker.Stop()

	dirty := false
	becameReady := false

	trySend := func() {
		if becameReady {
			select {
			case outChannel <- StatusMsg{Name: p.Name, Status: StatusRunning}:
				becameReady = false
			default:
			}
		}
		if !dirty {
			return
		}
		select {
		case outChannel <- OutputMsg{Name: p.Name}:
			dirty = false
		default:
		}
	}

	for {
		select {
		case data, ok := <-chunkChannel:
			if !ok {
				trySend()
				return
			}

			// Check ready pattern against raw bytes before emulator processing
			if !becameReady && p.readyPattern != nil {
				p.mu.Lock()
				if p.status != StatusRunning && p.readyPattern.Match(data) {
					p.readyAt = time.Now()
					p.status = StatusRunning
					becameReady = true
				}
				p.mu.Unlock()
			}

			// Feed raw bytes into the VT emulator. Capture the logFile
			// pointer under the lock but defer the actual disk write until
			// after unlock — a slow disk (NFS, contended FS) would otherwise
			// hold p.mu and block status queries and metrics sampling.
			p.mu.Lock()
			if p.emulator != nil {
				_, _ = p.emulator.Write(data)
			}
			logFile := p.logFile
			// Detect interactive prompts: if the chunk doesn't end with \n,
			// the process likely wrote a partial line and is waiting for input.
			// This works for line-based prompts and TUI frameworks like Ink
			// that end render frames with escape codes (no trailing newline).
			p.hasPrompt = data[len(data)-1] != '\n'
			p.unread = true
			p.mu.Unlock()
			if logFile != nil {
				_, _ = logFile.Write(data)
			}
			dirty = true

		case <-flushTicker.C:
			trySend()
		}
	}
}

// processTree indexes every host process by parent PID. Building it reads the
// parent of every process on the machine, so build it once per request.
type processTree struct {
	childrenOf map[int32][]*gops.Process
}

func loadProcessTree() processTree {
	tree := processTree{childrenOf: make(map[int32][]*gops.Process)}
	allProcs, err := gops.Processes()
	if err != nil {
		return tree
	}
	for _, p := range allProcs {
		ppid, err := p.Ppid()
		if err == nil && ppid > 0 {
			tree.childrenOf[ppid] = append(tree.childrenOf[ppid], p)
		}
	}
	return tree
}

func (t processTree) withDescendants(root *gops.Process) []*gops.Process {
	result := []*gops.Process{root}
	queue := []*gops.Process{root}
	for len(queue) > 0 {
		cur := queue[0]
		queue = queue[1:]
		for _, child := range t.childrenOf[cur.Pid] {
			result = append(result, child)
			queue = append(queue, child)
		}
	}
	return result
}

// stopSignal returns the syscall signal to use when stopping the process,
// based on the stop config. Defaults to SIGTERM.
func (p *Process) stopSignal() syscall.Signal {
	switch p.Cfg.Stop {
	case "SIGINT":
		return syscall.SIGINT
	case "SIGKILL", "hard-kill":
		return syscall.SIGKILL
	default:
		return syscall.SIGTERM
	}
}

// killProcessGroup sends the configured stop signal to the process group
// and walks the tree to catch escaped descendants. Must hold p.mu.
func (p *Process) killProcessGroup() {
	if p.cmd == nil || p.cmd.Process == nil {
		return
	}
	// If the tracked command has already exited, avoid signaling based on a potentially reused PID.
	if p.waitDone != nil {
		select {
		case <-p.waitDone:
			return
		default:
		}
	}

	sig := p.stopSignal()
	pid := p.cmd.Process.Pid
	if err := syscall.Kill(-pid, sig); err != nil {
		_ = p.cmd.Process.Signal(sig)
	}
	// Walk the full process tree to catch any descendants that escaped the
	// process group (e.g. pnpm spawns node as a detached child).
	if ps, err := gops.NewProcess(int32(pid)); err == nil {
		for _, proc := range loadProcessTree().withDescendants(ps) {
			_ = proc.SendSignal(sig)
		}
	}
}

// Stop sends SIGTERM, waits for exit, and escalates to SIGKILL.
func (p *Process) Stop() {
	p.mu.Lock()
	p.killProcessGroup()
	if p.ptmx != nil {
		_ = p.ptmx.Close()
		p.ptmx = nil
	}
	if p.stdinPipe != nil {
		_ = p.stdinPipe.Close()
		p.stdinPipe = nil
	}
	p.status = StatusStopped
	p.awaitingDeps = false
	cmd := p.cmd
	waitDone := p.waitDone
	p.mu.Unlock()

	if cmd == nil || cmd.Process == nil {
		return
	}

	// Wait for graceful exit, then escalate to SIGKILL
	if waitDone != nil {
		select {
		case <-waitDone:
			return
		case <-time.After(stopGracePeriod):
		}

		pid := cmd.Process.Pid
		if err := syscall.Kill(-pid, syscall.SIGKILL); err != nil && err != syscall.ESRCH {
			_ = cmd.Process.Kill()
		}

		// Give the kernel a moment to reap after SIGKILL
		select {
		case <-waitDone:
		case <-time.After(200 * time.Millisecond):
		}
	}
}

// Stops the process, clears its output buffer, and starts it again
func (p *Process) Restart(send func(tea.Msg)) {
	p.Stop()
	send(StatusMsg{Name: p.Name, Status: StatusPending})
	_ = p.Start(send)
}

// PID returns the OS PID of the running process, or 0 if not started.
func (p *Process) PID() int {
	p.mu.Lock()
	defer p.mu.Unlock()
	if p.cmd != nil && p.cmd.Process != nil {
		return p.cmd.Process.Pid
	}
	return 0
}

// WriteInput writes data to the process's stdin via the PTY.
func (p *Process) WriteInput(data []byte) error {
	p.mu.Lock()
	ptmx := p.ptmx
	stdinPipe := p.stdinPipe
	p.mu.Unlock()
	if ptmx != nil {
		_, err := ptmx.Write(data)
		return err
	}
	if stdinPipe != nil {
		// No terminal line discipline in pipe mode: translate \r to \n
		translated := bytes.ReplaceAll(data, []byte("\r"), []byte("\n"))
		_, err := stdinPipe.Write(translated)
		return err
	}
	return fmt.Errorf("process %s has no PTY or stdin pipe", p.Name)
}

// Updates the pty window size to keep output correctly reflowed
func (p *Process) Resize(cols, rows uint16) {
	p.mu.Lock()
	ptmx := p.ptmx
	if p.emulator != nil {
		p.emulator.Resize(int(cols), int(rows))
	}
	p.mu.Unlock()
	if ptmx != nil {
		_ = pty.Setsize(ptmx, &pty.Winsize{Rows: rows, Cols: cols})
	}
}
