package kdash

import (
	"context"
	"errors"
	"fmt"
	"os"
	"os/exec"
	"os/signal"
	"path/filepath"
	"strings"
	"syscall"
	"time"

	"dots/native/internal/tui"
)

func FindKdash() (string, error) {
	path, err := exec.LookPath("kdash")
	if err != nil {
		return "", errors.New("kdash не найден в PATH. Установите: brew install kdash")
	}
	if !isRegularFile(path) {
		return "", errors.New("kdash не найден в PATH. Установите: brew install kdash")
	}
	if self, err := os.Executable(); err == nil {
		if sameExecutable(path, self) {
			return "", errors.New("kdash в PATH указывает на dots-tools; установите настоящий kdash (brew install kdash)")
		}
	}
	return path, nil
}

func sameExecutable(a, b string) bool {
	ai, errA := os.Stat(a)
	bi, errB := os.Stat(b)
	if errA == nil && errB == nil && os.SameFile(ai, bi) {
		return true
	}
	ra, errA := filepath.EvalSymlinks(a)
	rb, errB := filepath.EvalSymlinks(b)
	return errA == nil && errB == nil && ra == rb
}

func ConfirmProtected(ctx context.Context, envs []Environment) error {
	var protected []Environment
	for _, env := range envs {
		if env.IsProtected() {
			protected = append(protected, env)
		}
	}
	if len(protected) == 0 || os.Getenv("KD_PROD_CONFIRMED") == "1" {
		return nil
	}
	if !tui.IsTerminal(os.Stdin) || !tui.IsTerminal(os.Stdout) {
		return errors.New("для доступа к prod нужен терминал или KD_PROD_CONFIRMED=1")
	}
	var lines []string
	lines = append(lines, "В сессию kdash входит защищённое окружение (внутри kdash нет read-only режима):")
	for _, env := range protected {
		ns := env.Namespace
		if ns == "" {
			ns = "all namespaces"
		}
		lines = append(lines, fmt.Sprintf("  %s · context=%s · namespace=%s", tui.Clean(env.Name), tui.Clean(env.Context), tui.Clean(ns)))
	}
	frame := tui.Frame{
		Brand: "kd",
		Title: "Подтверждение доступа к prod",
		Mode:  "PROD",
		Tone:  tui.Red,
		Intro: strings.Join(lines, "\n"),
	}
	if err := tui.Confirm(ctx, frame); err != nil {
		if ctx.Err() != nil {
			return ctx.Err()
		}
		return err
	}
	return nil
}

func Launch(ctx context.Context, envs []Environment) int {
	// Держим активный обработчик сигналов на всём этапе подготовки, чтобы не было окна SIG_DFL
	// пока открыт alternate screen или уже создан временный kubeconfig.
	sigCtx, stopPrep := signal.NotifyContext(ctx, syscall.SIGINT, syscall.SIGTERM, syscall.SIGHUP)
	defer stopPrep()

	docBytes, err := BuildDocument(envs)
	if err != nil {
		return failf("kd: %s", tui.Clean(err.Error()))
	}
	if sigCtx.Err() != nil {
		tui.ReleaseScreen()
		return 130
	}
	hasProtected := false
	for _, env := range envs {
		if env.IsProtected() {
			hasProtected = true
			break
		}
	}
	if hasProtected && os.Getenv("KD_PROD_CONFIRMED") != "1" && (!tui.IsTerminal(os.Stdin) || !tui.IsTerminal(os.Stdout)) {
		return failf("kd: для доступа к prod нужен терминал или KD_PROD_CONFIRMED=1")
	}
	if !tui.IsTerminal(os.Stdin) || !tui.IsTerminal(os.Stdout) {
		return failf("kd: для запуска kdash нужен интерактивный терминал")
	}
	kdashBin, err := FindKdash()
	if err != nil {
		return failf("kd: %s", tui.Clean(err.Error()))
	}
	if err := ConfirmProtected(sigCtx, envs); err != nil {
		if errors.Is(err, tui.ErrCanceled) || errors.Is(err, context.Canceled) || sigCtx.Err() != nil {
			tui.ReleaseScreen()
			return 130
		}
		return failf("kd: %s", tui.Clean(err.Error()))
	}

	// Перекрываем регистрацию до stopPrep(), чтобы сигнал никогда не откатывался в SIG_DFL.
	// signal.Notify (не Ignore) сбрасывается в SIG_DFL у ребёнка при exec,
	// а родитель остаётся жив до завершения kdash и удаляет временный kubeconfig.
	intCh := make(chan os.Signal, 2)
	termCh := make(chan os.Signal, 2)
	signal.Notify(intCh, syscall.SIGINT)
	signal.Notify(termCh, syscall.SIGTERM, syscall.SIGHUP)
	defer func() {
		signal.Stop(intCh)
		signal.Stop(termCh)
	}()
	if sigCtx.Err() != nil {
		tui.ReleaseScreen()
		return 130
	}
	stopPrep()
	tui.ReleaseScreen()
	select {
	case sig := <-termCh:
		if s, ok := sig.(syscall.Signal); ok {
			return 128 + int(s)
		}
		return 130
	default:
	}

	tempDir, kubeconfigPath, err := WriteTempKubeconfig(docBytes)
	if err != nil {
		return failf("kd: не удалось подготовить временный kubeconfig: %s", tui.Clean(err.Error()))
	}
	defer os.RemoveAll(tempDir)

	select {
	case sig := <-termCh:
		if s, ok := sig.(syscall.Signal); ok {
			return 128 + int(s)
		}
		return 130
	default:
	}

	args := []string{"-t", "100", "-c", envs[0].Name}
	if envs[0].Namespace != "" {
		args = append(args, "-n", envs[0].Namespace)
	}
	cmd := exec.Command(kdashBin, args...)
	cmd.Stdin = os.Stdin
	cmd.Stdout = os.Stdout
	cmd.Stderr = os.Stderr
	cmd.Env = childEnv(kubeconfigPath)

	if err := cmd.Start(); err != nil {
		return failf("kd: не удалось запустить kdash: %s", tui.Clean(err.Error()))
	}
	done := make(chan error, 1)
	go func() { done <- cmd.Wait() }()

	var waitErr error
	select {
	case waitErr = <-done:
	case sig := <-termCh:
		if cmd.Process != nil {
			_ = cmd.Process.Signal(sig)
		}
		grace := time.NewTimer(2 * time.Second)
		select {
		case waitErr = <-done:
			grace.Stop()
		case <-termCh:
			grace.Stop()
			if cmd.Process != nil {
				_ = cmd.Process.Signal(syscall.SIGKILL)
			}
			waitErr = <-done
		case <-grace.C:
			if cmd.Process != nil {
				_ = cmd.Process.Signal(syscall.SIGKILL)
			}
			waitErr = <-done
		}
	}

	if waitErr == nil {
		return 0
	}
	var exitErr *exec.ExitError
	if errors.As(waitErr, &exitErr) {
		if status, ok := exitErr.Sys().(syscall.WaitStatus); ok && status.Signaled() {
			return 128 + int(status.Signal())
		}
		return exitErr.ExitCode()
	}
	return 1
}

func resolveKdashConfigPath() string {
	if existing := os.Getenv("KDASH_CONFIG"); existing != "" {
		return ""
	}
	if xdg := os.Getenv("XDG_CONFIG_HOME"); xdg != "" {
		candidate := filepath.Join(xdg, "kdash", "config.yaml")
		if info, err := os.Stat(candidate); err == nil && info.Mode().IsRegular() {
			return candidate
		}
	}
	if home, err := os.UserHomeDir(); err == nil && home != "" {
		candidate := filepath.Join(home, ".config", "kdash", "config.yaml")
		if info, err := os.Stat(candidate); err == nil && info.Mode().IsRegular() {
			return candidate
		}
	}
	return ""
}

func childEnv(kubeconfigPath string) []string {
	base := os.Environ()
	out := make([]string, 0, len(base)+4)
	for _, entry := range base {
		key, _, _ := strings.Cut(entry, "=")
		switch key {
		case "KUBECONFIG", "KUBECTL_KUBERC", "KUBERC", "KD_PROD_CONFIRMED":
			continue
		}
		out = append(out, entry)
	}
	out = append(out,
		"KUBECONFIG="+kubeconfigPath,
		"KUBECTL_KUBERC=false",
		"KUBERC=off",
	)
	if cfg := resolveKdashConfigPath(); cfg != "" {
		out = append(out, "KDASH_CONFIG="+cfg)
	}
	return out
}
