package kdash

import (
	"context"
	"errors"
	"fmt"
	"os"
	"os/exec"
	"os/signal"
	"path/filepath"
	"sort"
	"strings"
	"syscall"
	"time"

	"dots/native/internal/tui"
	"github.com/mattn/go-runewidth"
)

type menuEntry struct {
	kind string
	env  string
}

func runMenu(ctx context.Context) int {
	if !tui.IsTerminal(os.Stdin) || !tui.IsTerminal(os.Stdout) {
		printHelp()
		return 0
	}
	sigCtx, stop := signal.NotifyContext(ctx, syscall.SIGINT, syscall.SIGTERM, syscall.SIGHUP)
	defer stop()
	endScreen := tui.HoldScreen()
	defer endScreen()

	notice := ""
	for {
		store, err := LoadStore()
		if err != nil {
			return failf("kd: %s", tui.Clean(err.Error()))
		}
		rows, entries, nonProdReady, allReady, protectedBroken := buildMenuRows(store)
		intro := ""
		if notice != "" {
			intro = notice
			notice = ""
		}
		if _, err := FindKdash(); err != nil {
			if intro != "" {
				intro += "\n"
			}
			intro += "kdash не найден в PATH · установите: brew install kdash"
		}
		frame := tui.Frame{
			Brand:  "kd",
			Title:  "Kubernetes · kdash",
			Mode:   "KDASH",
			Tone:   tui.Green,
			Intro:  intro,
			Footer: "Enter открыть · Ctrl+O настроить · Ctrl+X удалить · Esc выход",
		}
		idx, action, err := tui.SelectKey(sigCtx, frame, rows, []string{"ctrl-o", "ctrl-x"})
		if err != nil {
			if sigCtx.Err() != nil || errors.Is(err, context.Canceled) {
				return 130
			}
			if errors.Is(err, tui.ErrCanceled) {
				return 0
			}
			return failf("kd: %s", tui.Clean(err.Error()))
		}
		entry := entries[idx]

		switch action {
		case "ctrl-o":
			switch entry.kind {
			case "env":
				if err := setupEnv(sigCtx, store, entry.env); err != nil {
					if sigCtx.Err() != nil || errors.Is(err, context.Canceled) {
						return 130
					}
					if !errors.Is(err, tui.ErrCanceled) {
						notice = "Ошибка настройки: " + err.Error()
					}
				}
			case "add":
				if err := addCustomEnv(sigCtx, store); err != nil {
					if sigCtx.Err() != nil || errors.Is(err, context.Canceled) {
						return 130
					}
					if !errors.Is(err, tui.ErrCanceled) {
						notice = "Ошибка: " + err.Error()
					}
				}
			default:
				if err := pickEnvToSetup(sigCtx, store); err != nil {
					if sigCtx.Err() != nil || errors.Is(err, context.Canceled) {
						return 130
					}
					if !errors.Is(err, tui.ErrCanceled) {
						notice = "Ошибка настройки: " + err.Error()
					}
				}
			}
		case "ctrl-x":
			if entry.kind != "env" {
				continue
			}
			if _, ok := store.Find(entry.env); !ok {
				continue
			}
			confirmFrame := tui.Frame{
				Brand: "kd",
				Title: "Удалить привязку " + entry.env,
				Mode:  "ACTION",
				Tone:  tui.Red,
				Intro: "Исходный kubeconfig не изменяется; удаляется только привязка в kd.",
			}
			if err := tui.Confirm(sigCtx, confirmFrame); err == nil {
				store.Remove(entry.env)
				if err := SaveStore(store); err != nil {
					notice = "Не удалось сохранить: " + err.Error()
				} else {
					notice = "Удалена привязка: " + entry.env
				}
			} else if sigCtx.Err() != nil || errors.Is(err, context.Canceled) {
				return 130
			}
		case "enter":
			switch entry.kind {
			case "all":
				if len(nonProdReady) == 0 {
					if len(allReady) > 0 {
						notice = "Готов только prod · выберите prod или all+prod"
					} else {
						if err := pickEnvToSetup(sigCtx, store); err != nil {
							if sigCtx.Err() != nil || errors.Is(err, context.Canceled) {
								return 130
							}
							if !errors.Is(err, tui.ErrCanceled) {
								notice = "Ошибка настройки: " + err.Error()
							}
						}
					}
					continue
				}
				return Launch(sigCtx, nonProdReady)
			case "all-prod":
				if len(protectedBroken) > 0 {
					notice = "Исправьте защищённое окружение перед all+prod: " + strings.Join(protectedBroken, ", ")
					continue
				}
				hasProtectedReady := false
				for _, e := range allReady {
					if e.IsProtected() {
						hasProtectedReady = true
						break
					}
				}
				if !hasProtectedReady {
					notice = "Нет готового защищённого окружения · настройте prod"
					continue
				}
				return Launch(sigCtx, allReady)
			case "env":
				env, configured := store.Find(entry.env)
				if !configured {
					if err := setupEnv(sigCtx, store, entry.env); err != nil {
						if sigCtx.Err() != nil || errors.Is(err, context.Canceled) {
							return 130
						}
						if !errors.Is(err, tui.ErrCanceled) {
							notice = "Ошибка настройки: " + err.Error()
						}
					}
					continue
				}
				if err := CheckEnvReady(env, map[string]*KubeconfigDoc{}); err != nil {
					notice = fmt.Sprintf("%s: %s · Ctrl+O чтобы перенастроить", env.Name, err.Error())
					continue
				}
				return Launch(sigCtx, []Environment{env})
			case "setup":
				if err := pickEnvToSetup(sigCtx, store); err != nil {
					if sigCtx.Err() != nil || errors.Is(err, context.Canceled) {
						return 130
					}
					if !errors.Is(err, tui.ErrCanceled) {
						notice = "Ошибка настройки: " + err.Error()
					}
				}
			case "add":
				if err := addCustomEnv(sigCtx, store); err != nil {
					if sigCtx.Err() != nil || errors.Is(err, context.Canceled) {
						return 130
					}
					if !errors.Is(err, tui.ErrCanceled) {
						notice = "Ошибка: " + err.Error()
					}
				}
			}
		}
	}
}

func buildMenuRows(store *Store) ([]string, []menuEntry, []Environment, []Environment, []string) {
	cache := map[string]*KubeconfigDoc{}
	slots := store.OrderedSlots()
	var nonProdReady, allReady []Environment
	var protectedBroken []string
	hasProtectedReady := false

	envRows := make([]string, 0, len(slots))
	envEntries := make([]menuEntry, 0, len(slots))
	for _, name := range slots {
		env, ok := store.Find(name)
		envEntries = append(envEntries, menuEntry{kind: "env", env: name})
		if !ok {
			tag := ""
			if name == "prod" {
				tag = " · confirm"
			}
			envRows = append(envRows, fmt.Sprintf("%s\tне настроено\t—\tEnter настроить%s", name, tag))
			continue
		}
		err := CheckEnvReady(env, cache)
		ns := env.Namespace
		if ns == "" {
			ns = "all ns"
		}
		badge := ""
		if env.IsProtected() {
			badge = " · PROD"
		}
		if err != nil {
			if env.IsProtected() {
				protectedBroken = append(protectedBroken, name)
			}
			envRows = append(envRows, fmt.Sprintf("%s\tошибка\t%s\t%s", name, env.Context, err.Error()))
			continue
		}
		allReady = append(allReady, env)
		if env.IsProtected() {
			hasProtectedReady = true
		} else {
			nonProdReady = append(nonProdReady, env)
		}
		envRows = append(envRows, fmt.Sprintf("%s\tready\t%s\t%s%s", name, env.Context, ns, badge))
	}

	var rows []string
	var entries []menuEntry
	allSummary := "не настроено · Enter для настройки"
	if len(nonProdReady) > 0 {
		allSummary = fmt.Sprintf("%d готово", len(nonProdReady))
	}
	rows = append(rows, fmt.Sprintf("all\tВсе рабочие окружения\t%s\tпереключение в kdash", allSummary))
	entries = append(entries, menuEntry{kind: "all"})

	rows = append(rows, envRows...)
	entries = append(entries, envEntries...)

	if hasProtectedReady {
		rows = append(rows, "all+prod\tВсе окружения + защищённые\tтребуется yes\tпереключение в kdash")
		entries = append(entries, menuEntry{kind: "all-prod"})
	}
	rows = append(rows,
		"setup\tНастроить окружение\tвыбрать файл → контекст → namespace\tCtrl+O на строке",
		"+new\tДобавить окружение\tпроизвольное имя\t",
	)
	entries = append(entries, menuEntry{kind: "setup"}, menuEntry{kind: "add"})
	return rows, entries, nonProdReady, allReady, protectedBroken
}

func runSetupCommand(ctx context.Context, envName string) int {
	if !tui.IsTerminal(os.Stdin) || !tui.IsTerminal(os.Stdout) {
		return failf("kd setup: нужен интерактивный терминал")
	}
	store, err := LoadStore()
	if err != nil {
		return failf("kd: %s", tui.Clean(err.Error()))
	}
	sigCtx, stop := signal.NotifyContext(ctx, syscall.SIGINT, syscall.SIGTERM, syscall.SIGHUP)
	defer stop()
	endScreen := tui.HoldScreen()
	defer endScreen()

	if envName != "" {
		if !ValidEnvName(envName) {
			tui.ReleaseScreen()
			fmt.Fprintf(os.Stderr, "kd: некорректное имя окружения %q (a-z, 0-9, -, _)\n", envName)
			return 2
		}
		if err := setupEnv(sigCtx, store, envName); err != nil {
			if sigCtx.Err() != nil || errors.Is(err, context.Canceled) {
				return 130
			}
			if errors.Is(err, tui.ErrCanceled) {
				return 0
			}
			return failf("kd: %s", tui.Clean(err.Error()))
		}
		return 0
	}
	if err := pickEnvToSetup(sigCtx, store); err != nil {
		if sigCtx.Err() != nil || errors.Is(err, context.Canceled) {
			return 130
		}
		if errors.Is(err, tui.ErrCanceled) {
			return 0
		}
		return failf("kd: %s", tui.Clean(err.Error()))
	}
	return 0
}

func pickEnvToSetup(ctx context.Context, store *Store) error {
	slots := store.OrderedSlots()
	rows := make([]string, 0, len(slots)+1)
	for _, name := range slots {
		if env, ok := store.Find(name); ok {
			ns := env.Namespace
			if ns == "" {
				ns = "all ns"
			}
			rows = append(rows, fmt.Sprintf("%s\t%s\t%s\t%s", name, env.Context, ns, shortenHome(env.Kubeconfig)))
		} else {
			rows = append(rows, fmt.Sprintf("%s\tне настроено\t—\t—", name))
		}
	}
	rows = append(rows, "+new\tДобавить новое окружение\t—\t—")
	frame := tui.Frame{
		Brand:  "kd setup",
		Title:  "Выберите окружение",
		Mode:   "CONFIG",
		Tone:   tui.Yellow,
		Footer: "Enter выбрать · поиск · Esc назад",
	}
	idx, err := tui.Select(ctx, frame, rows)
	if err != nil {
		return err
	}
	if idx == len(slots) {
		return addCustomEnv(ctx, store)
	}
	return setupEnv(ctx, store, slots[idx])
}

func addCustomEnv(ctx context.Context, store *Store) error {
	notice := "Имя окружения: a-z, 0-9, - или _ (до 32 символов), например qa или sandbox"
	value := ""
	for {
		frame := tui.Frame{
			Brand:  "kd setup",
			Title:  "Новое окружение",
			Mode:   "CONFIG",
			Tone:   tui.Yellow,
			Intro:  notice,
			Prompt: "Имя",
		}
		name, err := tui.Input(ctx, frame, value)
		if err != nil {
			return err
		}
		name = strings.TrimSpace(strings.ToLower(name))
		if !ValidEnvName(name) {
			value = name
			notice = "Недопустимое имя: только a-z, 0-9, - и _ (не зарезервированное)"
			continue
		}
		return setupEnv(ctx, store, name)
	}
}

func setupEnv(ctx context.Context, store *Store, envName string) error {
	existing, hasExisting := store.Find(envName)

	// Шаг 1/3: выбор kubeconfig
	doc, err := pickKubeconfig(ctx, store, envName, existing.Kubeconfig)
	if err != nil {
		return err
	}

	// Шаг 2/3: выбор контекста
	ctxInfo, err := pickContext(ctx, envName, doc, existing.Context)
	if err != nil {
		return err
	}

	// Шаг 3/3: выбор namespace (по умолчанию — сохранённый или из контекста; Ctrl+O грузит из кластера)
	defaultNS := ctxInfo.Namespace
	if hasExisting && existing.Context == ctxInfo.Name && existing.Kubeconfig == doc.Path {
		defaultNS = existing.Namespace
	}
	namespace, err := pickNamespace(ctx, envName, doc.Path, ctxInfo.Name, defaultNS)
	if err != nil {
		return err
	}

	env := Environment{
		Name:       envName,
		Kubeconfig: doc.Path,
		Context:    ctxInfo.Name,
		Namespace:  namespace,
		Protected:  envName == "prod" || (hasExisting && existing.Protected),
	}
	store.Upsert(env)
	return SaveStore(store)
}

func pickKubeconfig(ctx context.Context, store *Store, envName, currentPath string) (*KubeconfigDoc, error) {
	discovered := DiscoverKubeconfigs(store)
	if currentPath != "" {
		sort.SliceStable(discovered, func(i, j int) bool {
			return discovered[i].Path == currentPath && discovered[j].Path != currentPath
		})
	}
	rows := make([]string, 0, len(discovered)+1)
	for _, f := range discovered {
		mark := ""
		if f.Path == currentPath {
			mark = "текущий"
		}
		rows = append(rows, fmt.Sprintf("%s\t%d ctx\t%s", shortenHome(f.Path), f.Contexts, mark))
	}
	rows = append(rows, "Указать путь вручную…\tввести путь к kubeconfig\t")

	frame := tui.Frame{
		Brand:  "kd setup · " + envName,
		Title:  "Шаг 1/3 · Файл kubeconfig",
		Mode:   "LOCAL",
		Tone:   tui.Yellow,
		Intro:  "Исходный kubeconfig и его current-context не изменяются.",
		Footer: "Enter выбрать · поиск · Esc назад",
	}
	idx, err := tui.Select(ctx, frame, rows)
	if err != nil {
		return nil, err
	}
	if idx < len(discovered) {
		return InspectKubeconfig(discovered[idx].Path)
	}
	notice := "Укажите путь к файлу kubeconfig (поддерживается ~/...)"
	value := shortenHome(currentPath)
	for {
		inputFrame := tui.Frame{
			Brand:  "kd setup · " + envName,
			Title:  "Шаг 1/3 · Путь к kubeconfig",
			Mode:   "LOCAL",
			Tone:   tui.Yellow,
			Intro:  notice,
			Prompt: "Файл",
		}
		raw, err := tui.Input(ctx, inputFrame, value)
		if err != nil {
			return nil, err
		}
		doc, err := InspectKubeconfig(raw)
		if err != nil {
			value = raw
			notice = "Ошибка: " + err.Error()
			continue
		}
		if len(doc.Contexts) == 0 {
			value = raw
			notice = "В файле нет контекстов: " + shortenHome(doc.Path)
			continue
		}
		return doc, nil
	}
}

func pickContext(ctx context.Context, envName string, doc *KubeconfigDoc, currentCtx string) (ContextInfo, error) {
	contexts := append([]ContextInfo(nil), doc.Contexts...)
	if currentCtx != "" {
		sort.SliceStable(contexts, func(i, j int) bool {
			return contexts[i].Name == currentCtx && contexts[j].Name != currentCtx
		})
	}
	rows := make([]string, len(contexts))
	for i, c := range contexts {
		ns := c.Namespace
		if ns == "" {
			ns = "—"
		}
		mark := ""
		if c.Name == currentCtx {
			mark = "текущий"
		}
		rows[i] = fmt.Sprintf("%s\t%s\t%s\t%s", c.Name, c.Cluster, ns, mark)
	}
	frame := tui.Frame{
		Brand:  "kd setup · " + envName,
		Title:  "Шаг 2/3 · Контекст",
		Mode:   "LOCAL",
		Tone:   tui.Yellow,
		Intro:  "Файл: " + shortenHome(doc.Path),
		Footer: "Enter выбрать · поиск · Esc назад",
	}
	idx, err := tui.Select(ctx, frame, rows)
	if err != nil {
		return ContextInfo{}, err
	}
	return contexts[idx], nil
}

func pickNamespace(ctx context.Context, envName, kubeconfigPath, contextName, initial string) (string, error) {
	value := initial
	notice := fmt.Sprintf("Контекст: %s\nПустое значение = все namespaces в kdash.", contextName)
	for {
		ns, action, err := namespaceInput(ctx, envName, notice, value)
		if err != nil {
			return "", err
		}
		if action == "ctrl-o" {
			list, err := fetchNamespaces(ctx, kubeconfigPath, contextName)
			if err != nil {
				if ctx.Err() != nil {
					return "", ctx.Err()
				}
				value = ns
				notice = "Не удалось загрузить namespaces: " + err.Error()
				continue
			}
			rows := append([]string{"(все namespaces)\tоткрывать kdash без фиксации namespace"}, list...)
			frame := tui.Frame{
				Brand:  "kd setup · " + envName,
				Title:  "Шаг 3/3 · Namespace из кластера",
				Mode:   "READ ONLY",
				Tone:   tui.Green,
				Intro:  "Контекст: " + contextName,
				Footer: "Enter выбрать · поиск · Esc ручной ввод",
			}
			idx, err := tui.Select(ctx, frame, rows)
			if err != nil {
				if ctx.Err() != nil {
					return "", ctx.Err()
				}
				if errors.Is(err, tui.ErrCanceled) {
					continue
				}
				return "", err
			}
			if idx == 0 {
				return "", nil
			}
			return list[idx-1], nil
		}
		ns = strings.TrimSpace(ns)
		if !ValidNamespace(ns) {
			value = ns
			notice = "Некорректный namespace: DNS label a-z, 0-9 и '-' до 63 символов (или пусто)."
			continue
		}
		return ns, nil
	}
}

func namespaceInput(ctx context.Context, envName, intro, value string) (string, string, error) {
	terminal, err := tui.Open()
	if err != nil {
		return "", "", err
	}
	defer terminal.Close()
	restore, err := tui.Raw(terminal)
	if err != nil {
		return "", "", err
	}
	defer restore()
	closeScreen := tui.Screen(terminal)
	defer closeScreen()

	ctx, cancel := context.WithCancel(ctx)
	defer cancel()
	keys := tui.Keys(ctx, terminal)
	painter := tui.NewPainter(terminal)
	ticker := time.NewTicker(150 * time.Millisecond)
	defer ticker.Stop()

	frame := tui.Frame{
		Brand:  "kd setup · " + envName,
		Title:  "Шаг 3/3 · Namespace",
		Mode:   "LOCAL",
		Tone:   tui.Yellow,
		Prompt: "Namespace",
		Footer: "Enter сохранить · Ctrl+O список из кластера · Ctrl+L очистить · Esc назад",
	}
	last := ""
	for {
		width, height := tui.Size(terminal)
		frame.Width, frame.Height, frame.Color = width, height, tui.ColorEnabled(terminal)
		wrapped := strings.Split(runewidth.Wrap(tui.CleanText(intro), max(1, width-1)), "\n")
		budget := max(0, height-8)
		if len(wrapped) > budget {
			wrapped = append(wrapped[:max(0, budget-1)], "…")
		}
		display := tui.Clean(value)
		frame.Body = strings.Join(wrapped, "\n") + "\n\nNamespace › " + tui.Clip(display, max(1, width-14)) + "█\n"
		rendered := frame.Render()
		if rendered != last {
			painter.Draw(frame)
			last = rendered
		}
		select {
		case <-ticker.C:
			continue
		case <-ctx.Done():
			return "", "", ctx.Err()
		case key, ok := <-keys:
			if !ok {
				if ctx.Err() != nil {
					return "", "", ctx.Err()
				}
				return "", "", tui.ErrCanceled
			}
			switch key.Name {
			case "esc", "ctrl-c", "ctrl-d":
				return "", "", tui.ErrCanceled
			case "enter":
				return value, "enter", nil
			case "ctrl-o":
				return value, "ctrl-o", nil
			case "ctrl-l":
				value = ""
			case "backspace":
				runes := []rune(value)
				if len(runes) > 0 {
					value = string(runes[:len(runes)-1])
				}
			case "text", "paste":
				value += tui.Clean(key.Text)
			}
		}
	}
}

func fetchNamespaces(ctx context.Context, kubeconfigPath, contextName string) ([]string, error) {
	kubectl, err := exec.LookPath("kubectl")
	if err != nil {
		return nil, errors.New("kubectl не найден в PATH")
	}
	reqCtx, cancel := context.WithTimeout(ctx, 8*time.Second)
	defer cancel()
	cmd := exec.CommandContext(reqCtx, kubectl,
		"--kubeconfig", kubeconfigPath,
		"--context", contextName,
		"get", "namespaces", "-o", "name",
	)
	cmd.Env = childEnv(kubeconfigPath)
	out, err := cmd.Output()
	if err != nil {
		if ctx.Err() != nil {
			return nil, ctx.Err()
		}
		return nil, errors.New("не удалось прочитать namespaces (проверьте доступ к кластеру)")
	}
	var names []string
	for _, line := range strings.Split(string(out), "\n") {
		line = strings.TrimSpace(strings.TrimPrefix(strings.TrimSpace(line), "namespace/"))
		if line != "" && ValidNamespace(line) {
			names = append(names, line)
		}
	}
	sort.Strings(names)
	if len(names) == 0 {
		return nil, errors.New("кластер вернул пустой список namespaces")
	}
	return names, nil
}

func shortenHome(path string) string {
	if path == "" {
		return ""
	}
	home, err := os.UserHomeDir()
	if err != nil || home == "" {
		return path
	}
	if path == home {
		return "~"
	}
	if strings.HasPrefix(path, home+string(filepath.Separator)) {
		return "~" + path[len(home):]
	}
	return path
}
