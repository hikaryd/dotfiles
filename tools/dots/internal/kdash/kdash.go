// Package kdash — быстрый лаунчер и настройщик окружений для kdash.
package kdash

import (
	"context"
	"encoding/json"
	"fmt"
	"os"
	"strings"

	"dots/native/internal/tui"
)

func failf(format string, args ...any) int {
	tui.ReleaseScreen()
	fmt.Fprintf(os.Stderr, format+"\n", args...)
	return 1
}

func Run(args []string) int {
	ctx := context.Background()
	if len(args) == 0 {
		return runMenu(ctx)
	}
	switch args[0] {
	case "-h", "--help", "help":
		if len(args) > 1 {
			fmt.Fprintln(os.Stderr, "kd: лишние аргументы для --help")
			return 2
		}
		printHelp()
		return 0
	case "status":
		return runStatus(args[1:])
	case "setup":
		if len(args) > 2 {
			fmt.Fprintln(os.Stderr, "Использование: kd setup [окружение]")
			return 2
		}
		target := ""
		if len(args) == 2 {
			if args[1] == "-h" || args[1] == "--help" {
				printHelp()
				return 0
			}
			target = args[1]
		}
		return runSetupCommand(ctx, target)
	case "all":
		includeProd := false
		for _, arg := range args[1:] {
			switch arg {
			case "--include-prod":
				includeProd = true
			case "-h", "--help":
				printHelp()
				return 0
			default:
				fmt.Fprintf(os.Stderr, "kd all: неизвестный аргумент %q\n", arg)
				return 2
			}
		}
		store, err := LoadStore()
		if err != nil {
			fmt.Fprintf(os.Stderr, "kd: %s\n", tui.Clean(err.Error()))
			return 1
		}
		envs := store.OrderedConfigured(includeProd)
		if includeProd {
			hasProtected := false
			for _, env := range envs {
				if env.IsProtected() {
					hasProtected = true
					break
				}
			}
			if !hasProtected {
				fmt.Fprintln(os.Stderr, "kd: защищённое окружение prod не настроено; выполните kd setup prod")
				return 1
			}
		}
		if len(envs) == 0 {
			if len(store.OrderedConfigured(true)) > 0 {
				fmt.Fprintln(os.Stderr, "kd: настроены только защищённые окружения; используйте kd prod или kd all --include-prod")
				return 1
			}
			fmt.Fprintln(os.Stderr, "kd: нет настроенных окружений; выполните kd setup")
			return 1
		}
		return Launch(ctx, envs)
	default:
		if strings.HasPrefix(args[0], "-") || len(args) > 1 {
			fmt.Fprintln(os.Stderr, "Использование: kd [окружение | all [--include-prod] | setup [окружение] | status [--json]]")
			return 2
		}
		envName := args[0]
		if !ValidEnvName(envName) {
			fmt.Fprintf(os.Stderr, "kd: некорректное имя окружения %q\n", envName)
			return 2
		}
		store, err := LoadStore()
		if err != nil {
			fmt.Fprintf(os.Stderr, "kd: %s\n", tui.Clean(err.Error()))
			return 1
		}
		env, ok := store.Find(envName)
		if !ok {
			fmt.Fprintf(os.Stderr, "kd: окружение %s не настроено; выполните kd setup %s\n", envName, envName)
			return 1
		}
		return Launch(ctx, []Environment{env})
	}
}

func runStatus(args []string) int {
	asJSON := false
	for _, arg := range args {
		switch arg {
		case "--json":
			asJSON = true
		case "-h", "--help":
			printHelp()
			return 0
		default:
			fmt.Fprintln(os.Stderr, "Использование: kd status [--json]")
			return 2
		}
	}
	store, err := LoadStore()
	if err != nil {
		fmt.Fprintf(os.Stderr, "kd: %s\n", tui.Clean(err.Error()))
		return 1
	}
	cfgPath, _ := ConfigPath()
	_, kdashErr := FindKdash()
	cache := map[string]*KubeconfigDoc{}

	type envStatus struct {
		Name       string `json:"name"`
		Status     string `json:"status"`
		Context    string `json:"context,omitempty"`
		Namespace  string `json:"namespace,omitempty"`
		Kubeconfig string `json:"kubeconfig,omitempty"`
		Protected  bool   `json:"protected,omitempty"`
		Problem    string `json:"problem,omitempty"`
	}
	var statuses []envStatus
	for _, name := range store.OrderedSlots() {
		env, ok := store.Find(name)
		if !ok {
			statuses = append(statuses, envStatus{Name: name, Status: "unconfigured", Protected: name == "prod"})
			continue
		}
		st := envStatus{
			Name:       env.Name,
			Status:     "ready",
			Context:    env.Context,
			Namespace:  env.Namespace,
			Kubeconfig: env.Kubeconfig,
			Protected:  env.IsProtected(),
		}
		if err := CheckEnvReady(env, cache); err != nil {
			st.Status = "error"
			st.Problem = err.Error()
		}
		statuses = append(statuses, st)
	}
	if asJSON {
		payload := map[string]any{
			"config":          cfgPath,
			"kdash_available": kdashErr == nil,
			"environments":    statuses,
		}
		enc := json.NewEncoder(os.Stdout)
		enc.SetIndent("", "  ")
		_ = enc.Encode(payload)
		return 0
	}
	var body strings.Builder
	fmt.Fprintf(&body, "Конфиг: %s\n\n", tui.Clean(shortenHome(cfgPath)))
	for _, st := range statuses {
		ns := st.Namespace
		if ns == "" {
			ns = "all ns"
		}
		if st.Status == "unconfigured" {
			fmt.Fprintf(&body, "  %-10s не настроено\n", st.Name)
			continue
		}
		tag := ""
		if st.Protected {
			tag = " [PROD]"
		}
		if st.Status == "error" {
			fmt.Fprintf(&body, "  %-10s ОШИБКА · %s (%s)\n", st.Name, tui.Clean(st.Problem), tui.Clean(shortenHome(st.Kubeconfig)))
		} else {
			fmt.Fprintf(&body, "  %-10s ready  · %s · %s · %s%s\n", st.Name, tui.Clean(st.Context), tui.Clean(ns), tui.Clean(shortenHome(st.Kubeconfig)), tag)
		}
	}
	body.WriteString("\n")
	if kdashErr == nil {
		body.WriteString("✓ kdash найден в PATH\n")
	} else {
		body.WriteString("! kdash не найден в PATH (brew install kdash)\n")
	}
	frame := tui.Frame{
		Brand:  "kd",
		Title:  "Окружения kdash",
		Mode:   "LOCAL",
		Tone:   tui.Green,
		Body:   body.String(),
		Footer: "kd открыть меню · kd setup настроить · kd status --json",
	}
	frame.Width, _ = tui.Size(os.Stdout)
	frame.Color = tui.ColorEnabled(os.Stdout)
	fmt.Print(frame.Render())
	return 0
}

func printHelp() {
	frame := tui.Frame{
		Brand: "kd",
		Title: "Kubernetes · kdash",
		Mode:  "LOCAL",
		Tone:  tui.Green,
		Body: strings.TrimSpace(`
Использование
  kd                        интерактивное меню окружений и настройка
  kd <env>                  открыть изолированный kdash для одного окружения
  kd all [--include-prod]   открыть kdash со всеми рабочими окружениями
  kd setup [env]            настроить окружение (файл → контекст → namespace)
  kd status [--json]        показать статус окружений без вывода секретов

Инварианты
  · Исходные kubeconfig и current-context не изменяются.
  · Одиночный запуск изолирует строго один контекст во временном 0600-файле.
  · Общий запуск (all) исключает prod по умолчанию; доступ к prod требует yes.
  · Конфиг хранится отдельно в ~/.config/dots/kdash-envs.yaml.

Клавиши в меню
  Enter открыть · Ctrl+O настроить · Ctrl+X удалить · поиск · Esc выход
`),
		Footer: "brew install kdash · тема: ~/.config/kdash/config.yaml",
	}
	frame.Width, _ = tui.Size(os.Stdout)
	frame.Color = tui.ColorEnabled(os.Stdout)
	fmt.Print(frame.Render())
}
