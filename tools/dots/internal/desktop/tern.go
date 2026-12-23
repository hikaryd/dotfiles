package desktop

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"os/signal"
	"path/filepath"
	"regexp"
	"runtime"
	"slices"
	"sort"
	"strconv"
	"strings"
	"syscall"
	"time"

	"dots/native/internal/mux"
)

// Claude в VM стартует позже своего ssh, а на холодную ждёт и запуск самой VM. Отрицательный допуск — на расхождение часов.
const (
	claudeStartEarly = 3 * time.Second
	claudeStartLate  = 2 * time.Minute
)

type ternPane struct {
	id, path, program string
	pid               int
	active            bool
	agent             ternAgent
	block             uint64
}

// ternAgent — команда для новой панели; run=false означает «набрать без Enter».
type ternAgent struct {
	label, dir, command, note string
	run                       bool
}

type ternWindow struct {
	index  int
	name   string
	active bool
	layout *ternNode
	panes  map[string]*ternPane
	order  []*ternPane
}

type ternSession struct {
	name, target string
	windows      []*ternWindow
}

type ternNode struct {
	pane  string
	right bool
	ratio float64
	a, b  *ternNode
}

type ternRatio struct {
	Ratio float64    `json:"ratio"`
	A     *ternRatio `json:"a,omitempty"`
	B     *ternRatio `json:"b,omitempty"`
}

type ternRatioTab struct {
	Pane uint64     `json:"pane"`
	Tree *ternRatio `json:"tree"`
}

type ternProcess struct {
	pid, parent int
	started     time.Time
	command     string
}

type claudeSession struct {
	ID        string `json:"id"`
	Dir       string `json:"dir"`
	StartedAt int64  `json:"started_at"`
	Status    string `json:"status"`
}

type guestSessions struct {
	Running  bool   `json:"running"`
	Home     string `json:"home"`
	Projects []struct {
		Name     string `json:"name"`
		HostPath string `json:"host_path"`
	} `json:"projects"`
	Sessions []claudeSession `json:"sessions"`
}

var (
	// Идентификатор попадает в командную строку на хосте, а приходит из VM.
	claudeSessionID = regexp.MustCompile(`^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$`)
	guestAgent      = regexp.MustCompile(`bash -lc '(?:cd \$HOME/([^\s'"]+) && )?exec (claude|agy-profile-vm)(?: (.*))?'$`)
	agyProfileName  = regexp.MustCompile(`^agy[0-9]+$`)
	localAgents     = map[string]string{"pi": "pi --continue", "opencode": "opencode --continue", "codex": "codex resume --last"}
	plainShells     = []string{"nu", "zsh", "bash", "sh", "fish", "dots-nu", "login"}
	claudeKeptFlags = map[string]bool{"--dangerously-skip-permissions": false, "--permission-mode": true, "--model": true}
)

func ternBinary() (string, error) {
	if available("tern") {
		return "tern", nil
	}
	for _, app := range []string{"/Applications", filepath.Join(home(), "Applications")} {
		p := filepath.Join(app, "Tern.app/Contents/MacOS/tern")
		if isFile(p) {
			return p, nil
		}
	}
	return "", errors.New("Tern не найден: запустите ./install")
}

func ternDataDir() string {
	base := envOr("XDG_STATE_HOME", filepath.Join(home(), ".local/state")) + "/tern"
	if runtime.GOOS == "darwin" {
		base = filepath.Join(home(), "Library/Application Support/Tern")
	}
	return filepath.Join(envOr("TERN_CONFIG_DIR", base), "plugin-data/dots")
}

// tmuxLayoutCell — узел раскладки tmux 3.8+; до 3.8 раскладка приходила строкой со скобками.
type tmuxLayoutCell struct {
	Type   string `json:"t"`
	Width  int    `json:"w"`
	Height int    `json:"h"`
	Pane   string `json:"I"`
	// Без этого поля encoding/json, не различая регистр, запишет «i» в Pane.
	Index int              `json:"i"`
	Cells []tmuxLayoutCell `json:"c"`
}

func (c tmuxLayoutCell) node() (*ternNode, error) {
	bad := errors.New("Некорректная раскладка tmux")
	if c.Type == "p" {
		if !tmuxPaneID.MatchString(c.Pane) {
			return nil, bad
		}
		return &ternNode{pane: c.Pane}, nil
	}
	if (c.Type != "h" && c.Type != "v") || len(c.Cells) == 0 {
		return nil, bad
	}
	right := c.Type == "h"
	var nodes []*ternNode
	var sizes []int
	for _, child := range c.Cells {
		n, err := child.node()
		if err != nil {
			return nil, err
		}
		size := child.Height
		if right {
			size = child.Width
		}
		if size <= 0 {
			return nil, bad
		}
		nodes, sizes = append(nodes, n), append(sizes, size)
	}
	return joinTmuxCells(right, nodes, sizes), nil
}

func joinTmuxCells(right bool, nodes []*ternNode, sizes []int) *ternNode {
	n := nodes[len(nodes)-1]
	size := sizes[len(sizes)-1]
	for i := len(nodes) - 2; i >= 0; i-- {
		n = &ternNode{right: right, ratio: float64(sizes[i]) / float64(sizes[i]+size), a: nodes[i], b: n}
		size += sizes[i] + 1
	}
	return n
}

func parseTmuxLayout(s string) (*ternNode, error) {
	if strings.HasPrefix(s, "{") {
		var layout struct {
			Version int            `json:"V"`
			Root    tmuxLayoutCell `json:"L"`
		}
		if err := json.Unmarshal([]byte(s), &layout); err != nil || layout.Version != 2 {
			return nil, errors.New("Неизвестный формат раскладки tmux: " + truncate(printable(s), 80))
		}
		return layout.Root.node()
	}
	_, body, ok := strings.Cut(s, ",")
	if !ok {
		return nil, errors.New("Некорректная раскладка tmux")
	}
	n, _, _, rest, err := tmuxCell(body)
	if err == nil && rest != "" {
		err = errors.New("Некорректная раскладка tmux")
	}
	return n, err
}

var tmuxCellHead = regexp.MustCompile(`^(\d+)x(\d+),\d+,\d+`)

func tmuxCell(s string) (n *ternNode, w, h int, rest string, err error) {
	bad := errors.New("Некорректная раскладка tmux")
	m := tmuxCellHead.FindStringSubmatch(s)
	if m == nil {
		return nil, 0, 0, "", bad
	}
	w, _ = strconv.Atoi(m[1])
	h, _ = strconv.Atoi(m[2])
	s = s[len(m[0]):]
	if s == "" {
		return nil, 0, 0, "", bad
	}
	if s[0] == ',' {
		end := 1
		for end < len(s) && s[end] >= '0' && s[end] <= '9' {
			end++
		}
		if end == 1 {
			return nil, 0, 0, "", bad
		}
		return &ternNode{pane: "%" + s[1:end]}, w, h, s[end:], nil
	}
	closing := map[byte]byte{'{': '}', '[': ']'}[s[0]]
	if closing == 0 {
		return nil, 0, 0, "", bad
	}
	right := s[0] == '{'
	var nodes []*ternNode
	var sizes []int
	for {
		child, cw, ch, tail, e := tmuxCell(s[1:])
		if e != nil {
			return nil, 0, 0, "", e
		}
		nodes = append(nodes, child)
		if right {
			sizes = append(sizes, cw)
		} else {
			sizes = append(sizes, ch)
		}
		if tail == "" {
			return nil, 0, 0, "", bad
		}
		s = tail
		if s[0] == closing {
			break
		}
		if s[0] != ',' {
			return nil, 0, 0, "", bad
		}
	}
	return joinTmuxCells(right, nodes, sizes), w, h, s[1:], nil
}

func (n *ternNode) first() string {
	for n.a != nil {
		n = n.a
	}
	return n.pane
}

func (n *ternNode) ratios() *ternRatio {
	if n.a == nil {
		return nil
	}
	return &ternRatio{Ratio: n.ratio, A: n.a.ratios(), B: n.b.ratios()}
}

func captureForTern() ([]*ternSession, error) {
	r, err := captureCommand(5*time.Second, 16*maxBytes, "", nil, mux.Argv("list-panes", "-a", "-F",
		"#{session_name}\t#{window_index}\t#{window_active}\t#{automatic-rename}\t#{window_layout}\t#{pane_id}\t#{pane_active}\t#{pane_pid}\t#{pane_current_command}\t#{window_name}\t#{pane_current_path}")...)
	if err != nil {
		return nil, err
	}
	if noTmuxServer(r) {
		return nil, nil
	}
	if r.code != 0 {
		return nil, errors.New("tmux не отдал список панелей")
	}
	var sessions []*ternSession
	for _, line := range strings.Split(strings.TrimRight(r.out, "\n"), "\n") {
		f := strings.SplitN(line, "\t", 11)
		if len(f) != 11 || !cleanText(f[0]) {
			return nil, errors.New("Некорректный список панелей tmux")
		}
		index, e1 := strconv.Atoi(f[1])
		pid, e2 := strconv.Atoi(f[7])
		if e1 != nil || e2 != nil || !tmuxPaneID.MatchString(f[5]) {
			return nil, errors.New("Некорректный список панелей tmux")
		}
		if len(sessions) == 0 || sessions[len(sessions)-1].name != f[0] {
			sessions = append(sessions, &ternSession{name: f[0], target: f[0]})
		}
		s := sessions[len(sessions)-1]
		if len(s.windows) == 0 || s.windows[len(s.windows)-1].index != index {
			layout, e := parseTmuxLayout(f[4])
			if e != nil {
				return nil, e
			}
			w := &ternWindow{index: index, active: f[2] == "1", layout: layout, panes: map[string]*ternPane{}}
			if f[3] != "1" && cleanText(f[9]) {
				w.name = f[9]
			}
			s.windows = append(s.windows, w)
		}
		w := s.windows[len(s.windows)-1]
		path := directory(f[10])
		if path == "" {
			path = home()
		}
		p := &ternPane{id: f[5], path: path, program: f[8], pid: pid, active: f[6] == "1"}
		w.panes[p.id] = p
		w.order = append(w.order, p)
	}
	// Хоткей scratch в плагине ищет сессию без подчёркивания.
	scratch := strings.TrimPrefix(scratchSession, "_")
	if !slices.ContainsFunc(sessions, func(s *ternSession) bool { return s.name == scratch }) {
		for _, s := range sessions {
			if s.name == scratchSession {
				s.target = scratch
			}
		}
	}
	return sessions, nil
}

func ternProcesses() (map[int][]ternProcess, error) {
	r, err := captureCommand(5*time.Second, 16*maxBytes, "", append(os.Environ(), "LC_ALL=C"), "ps", "-axww", "-o", "pid=,ppid=,lstart=,command=")
	if err != nil {
		return nil, err
	}
	if r.code != 0 {
		return nil, errors.New("ps не отдал список процессов")
	}
	children := map[int][]ternProcess{}
	line := regexp.MustCompile(`^\s*(\d+)\s+(\d+)\s+(\S+\s+\S+\s+\S+\s+\S+\s+\d{4})\s+(.*)$`)
	for _, s := range strings.Split(r.out, "\n") {
		m := line.FindStringSubmatch(s)
		if m == nil {
			continue
		}
		pid, _ := strconv.Atoi(m[1])
		parent, _ := strconv.Atoi(m[2])
		started, e := time.ParseInLocation("Mon Jan 2 15:04:05 2006", strings.Join(strings.Fields(m[3]), " "), time.Local)
		if e != nil {
			continue
		}
		children[parent] = append(children[parent], ternProcess{pid: pid, parent: parent, started: started, command: m[4]})
	}
	return children, nil
}

func descendants(children map[int][]ternProcess, pid int) []ternProcess {
	var all []ternProcess
	queue := []int{pid}
	seen := map[int]bool{}
	for len(queue) > 0 {
		next := queue[0]
		queue = queue[1:]
		if seen[next] {
			continue
		}
		seen[next] = true
		for _, p := range children[next] {
			all = append(all, p)
			queue = append(queue, p.pid)
		}
	}
	return all
}

func readGuestSessions() (guestSessions, error) {
	var g guestSessions
	bin := filepath.Join(home(), ".local/bin/anclav-work")
	if !exists(bin) {
		return g, nil
	}
	r, err := captureCommand(40*time.Second, maxBytes, "", nil, bin, "sessions")
	if err != nil {
		return g, err
	}
	if r.code != 0 || json.Unmarshal([]byte(r.out), &g) != nil {
		return guestSessions{}, errors.New("anclav-work sessions не ответил")
	}
	return g, nil
}

func (g guestSessions) hostDir(rel, fallback string) string {
	rest, ok := strings.CutPrefix(rel, "work/")
	if !ok {
		return fallback
	}
	alias, sub, _ := strings.Cut(rest, "/")
	for _, p := range g.Projects {
		if p.Name == alias {
			if dir := directory(filepath.Join(p.HostPath, filepath.FromSlash(sub))); dir != "" && within(dir, p.HostPath) {
				return dir
			}
		}
	}
	return fallback
}

func localClaude(p ternProcess) (claudeSession, bool) {
	var s struct {
		ID        string `json:"sessionId"`
		Status    string `json:"status"`
		StartedAt int64  `json:"startedAt"`
	}
	b, err := os.ReadFile(filepath.Join(home(), ".claude/sessions", strconv.Itoa(p.pid)+".json"))
	if err != nil || json.Unmarshal(b, &s) != nil || !claudeSessionID.MatchString(s.ID) || !startsAfter(p.started, s.StartedAt) {
		return claudeSession{}, false
	}
	return claudeSession{ID: s.ID, Status: s.Status}, true
}

func keepClaudeFlags(args string) string {
	// Аргумент в кавычках может быть текстом запроса, внутри которого встретился флаг.
	if strings.ContainsAny(args, `'"\\`) {
		return ""
	}
	kept := ""
	fields := strings.Fields(args)
	safe := regexp.MustCompile(`^[A-Za-z0-9._:\[\]-]+$`)
	for i := 0; i < len(fields); i++ {
		value, ok := claudeKeptFlags[fields[i]]
		if !ok {
			continue
		}
		if !value {
			kept += " " + fields[i]
		} else if i+1 < len(fields) && safe.MatchString(fields[i+1]) {
			kept += " " + fields[i] + " '" + fields[i+1] + "'"
			i++
		}
	}
	return kept
}

// ternQuote годится и для nu, и для POSIX: внутри одинарных кавычек экранирования в nu нет.
func ternQuote(s string) (string, bool) {
	return "'" + s + "'", !strings.Contains(s, "'") && cleanText(s)
}

func startsAfter(process time.Time, claude int64) bool {
	gap := time.UnixMilli(claude).Sub(process)
	return gap >= -claudeStartEarly && gap <= claudeStartLate
}

type guestClaude struct {
	pane     *ternPane
	started  time.Time
	rel, arg string
}

func planAgents(sessions []*ternSession) error {
	children, err := ternProcesses()
	if err != nil {
		return err
	}
	var claudes []guestClaude
	type agyKey struct{ profile, dir string }
	agy := map[agyKey][]*ternPane{}
	for _, s := range sessions {
		for _, w := range s.windows {
			for _, p := range w.order {
				for _, proc := range descendants(children, p.pid) {
					if m := guestAgent.FindStringSubmatch(proc.command); m != nil && strings.HasPrefix(proc.command, "/usr/bin/ssh ") {
						if m[2] == "claude" {
							claudes = append(claudes, guestClaude{p, proc.started, m[1], m[3]})
						} else if name, _, _ := strings.Cut(m[3], " "); agyProfileName.MatchString(name) {
							key := agyKey{name, m[1]}
							agy[key] = append(agy[key], p)
						}
						break
					}
					if c, ok := localClaude(proc); ok {
						p.agent = ternAgent{label: "Claude на Mac", command: filepath.Join(home(), ".local/bin/claude") + " --resume " + c.ID, run: c.Status == "idle"}
						if within(resolve(filepath.Join(home(), ".local/bin/claude")), resolve(filepath.Join(home(), ".local/share/anclav-work"))) {
							p.agent.run = false
							p.agent.note = "команда claude теперь ведёт в VM, сессия с Mac откроется там"
						} else if !p.agent.run {
							p.agent.note = "сейчас работает"
						}
						break
					}
					name, _, _ := strings.Cut(proc.command, " ")
					if command := localAgents[filepath.Base(name)]; command != "" {
						p.agent = ternAgent{label: filepath.Base(name), command: command, note: "откроет последний диалог этого каталога"}
						break
					}
				}
			}
		}
	}
	guest := guestSessions{}
	if len(claudes) > 0 || len(agy) > 0 {
		if guest, err = readGuestSessions(); err != nil {
			fmt.Fprintln(os.Stderr, "Сессии VM не получены, выбирать их придётся вручную (помогает ./install):", err)
		}
	}
	matchGuestClaude(claudes, guest)
	for key, panes := range agy {
		for _, p := range panes {
			dir := guest.hostDir(key.dir, p.path)
			quoted, ok := ternQuote(dir)
			if !ok {
				p.agent = ternAgent{label: key.profile, note: "откройте вручную: каталог с кавычкой"}
				continue
			}
			note := "откроет последний диалог этого каталога"
			if len(panes) > 1 {
				note = "таких панелей несколько: выберите диалог сами"
			}
			p.agent = ternAgent{label: key.profile, dir: dir, command: key.profile + " " + quoted + " -- --continue", note: note}
		}
	}
	return nil
}

// matchGuestClaude возобновляет сессию сам, только если она подходит панели единственным образом.
func matchGuestClaude(claudes []guestClaude, guest guestSessions) {
	sort.SliceStable(claudes, func(i, j int) bool { return claudes[i].started.Before(claudes[j].started) })
	sessions := append([]claudeSession(nil), guest.Sessions...)
	sort.SliceStable(sessions, func(i, j int) bool { return sessions[i].StartedAt < sessions[j].StartedAt })
	matched, sure, used := map[int]int{}, map[int]bool{}, map[int]bool{}
	candidates := func(i int) []int {
		var found []int
		for j, s := range sessions {
			if !used[j] && claudeSessionID.MatchString(s.ID) && s.Dir == filepath.Join(guest.Home, claudes[i].rel) && startsAfter(claudes[i].started, s.StartedAt) {
				found = append(found, j)
			}
		}
		return found
	}
	for progress := true; progress; {
		progress = false
		only := map[int][]int{}
		for i := range claudes {
			if _, done := matched[i]; !done {
				if c := candidates(i); len(c) == 1 {
					only[c[0]] = append(only[c[0]], i)
				}
			}
		}
		for j, panes := range only {
			if len(panes) == 1 {
				matched[panes[0]], sure[panes[0]], used[j], progress = j, true, true, true
			}
		}
	}
	for i := range claudes {
		if _, done := matched[i]; !done {
			if c := candidates(i); len(c) > 0 {
				matched[i], used[c[0]] = c[0], true
			}
		}
	}
	// Лишняя панель или сессия в каталоге значит, что и «единственное» совпадение могло быть чужим.
	loose := map[string]bool{}
	for i, c := range claudes {
		if !sure[i] {
			loose[filepath.Join(guest.Home, c.rel)] = true
		}
	}
	for j, s := range sessions {
		if !used[j] {
			loose[s.Dir] = true
		}
	}
	for i, c := range claudes {
		dir := guest.hostDir(c.rel, c.pane.path)
		quoted, ok := ternQuote(dir)
		if !ok {
			c.pane.agent = ternAgent{label: "Claude в VM", note: "откройте вручную: каталог с кавычкой"}
			continue
		}
		agent := ternAgent{label: "Claude в VM", dir: dir, command: "aclaude " + quoted + " --" + keepClaudeFlags(c.arg) + " --resume"}
		j, found := matched[i]
		switch {
		case !found:
			agent.note = "сессия не опознана: выберите её в списке"
		case loose[filepath.Join(guest.Home, c.rel)]:
			agent.command += " " + sessions[j].ID
			agent.note = "в каталоге несколько сессий: проверьте, та ли откроется"
		case sessions[j].Status != "idle":
			agent.command += " " + sessions[j].ID
			agent.note = "сейчас работает"
		default:
			agent.command += " " + sessions[j].ID
			agent.run = true
		}
		c.pane.agent = agent
	}
}

type tern struct{ bin string }

func (t tern) json(target any, args ...string) error {
	r, err := captureCommand(20*time.Second, 16*maxBytes, "", nil, append([]string{t.bin}, args...)...)
	if err != nil {
		return err
	}
	if r.code != 0 {
		return fmt.Errorf("tern %s: %s", args[0], truncate(printable(strings.TrimSpace(r.err)), 200))
	}
	if target == nil {
		return nil
	}
	return json.Unmarshal([]byte(r.out), target)
}

func (t tern) sessions() (map[string]uint64, error) {
	var listed struct {
		Sessions []struct {
			ID   uint64 `json:"id"`
			Name string `json:"name"`
		} `json:"sessions"`
	}
	err := t.json(&listed, "ls", "--json")
	ids := map[string]uint64{}
	for _, s := range listed.Sessions {
		ids[s.Name] = s.ID
	}
	return ids, err
}

type ternPlace struct{ Session, Tab, Block uint64 }

func (t tern) build(w *ternWindow, n *ternNode, block uint64) error {
	if n.a == nil {
		w.panes[n.pane].block = block
		return nil
	}
	dir := "down"
	if n.right {
		dir = "right"
	}
	var place ternPlace
	if err := t.json(&place, "split", strconv.FormatUint(block, 10), dir, "--json", "--cwd", w.panes[n.b.first()].path); err != nil {
		return err
	}
	if err := t.build(w, n.a, block); err != nil {
		return err
	}
	return t.build(w, n.b, place.Block)
}

func (t tern) create(s *ternSession) (id uint64, err error) {
	for i, w := range s.windows {
		var place ternPlace
		cwd := w.panes[w.layout.first()].path
		if i == 0 {
			err = t.json(&place, "new", "session", s.target, "--json", "--cwd", cwd)
			id = place.Session
		} else {
			// По имени нельзя: числовое имя сессии tmux Tern примет за id чужой сессии.
			err = t.json(&place, "new", "tab", strconv.FormatUint(id, 10), "--json", "--cwd", cwd)
		}
		if err == nil && w.name != "" {
			err = t.json(nil, "rename", "tab", strconv.FormatUint(place.Block, 10), w.name)
		}
		if err == nil {
			err = t.build(w, w.layout, place.Block)
		}
		if err != nil {
			return id, err
		}
	}
	return id, nil
}

func (t tern) start(p *ternPane) error {
	if p.agent.command == "" {
		return nil
	}
	block := strconv.FormatUint(p.block, 10)
	if err := t.json(nil, "wait", block, "--until", "prompt", "--timeout", "15"); err != nil {
		p.agent.run = false
		p.agent.note = "шелл не ответил вовремя, проверьте набранную команду"
	}
	if p.agent.run {
		return t.json(nil, "run", block, p.agent.command)
	}
	return t.json(nil, "send", block, "text", p.agent.command)
}

func (t tern) focus(sessions []*ternSession, active string) error {
	sort.SliceStable(sessions, func(i, j int) bool { return sessions[i].name != active && sessions[j].name == active })
	for _, s := range sessions {
		windows := append([]*ternWindow(nil), s.windows...)
		sort.SliceStable(windows, func(i, j int) bool { return !windows[i].active && windows[j].active })
		for _, w := range windows {
			for _, p := range w.order {
				if p.active {
					if err := t.json(nil, "focus", strconv.FormatUint(p.block, 10)); err != nil {
						return err
					}
				}
			}
		}
	}
	return nil
}

func printTernPlan(sessions []*ternSession) {
	for _, s := range sessions {
		fmt.Printf("\n%s\n", s.target)
		for i, w := range s.windows {
			name := w.name
			if name == "" {
				name = "без имени"
			}
			fmt.Printf("  %d · %s\n", i+1, name)
			for _, p := range w.order {
				what := "шелл"
				switch {
				case p.agent.label != "" && p.agent.run:
					what = p.agent.label + " · продолжится сам"
				case p.agent.label != "" && p.agent.command != "":
					what = p.agent.label + " · " + p.agent.note + "; команда ждёт Enter"
				case p.agent.label != "":
					what = p.agent.label + " · " + p.agent.note
				case !has(strings.TrimPrefix(p.program, "-"), plainShells...):
					what = "шелл (в tmux открыт " + printable(p.program) + ", он не переносится)"
				}
				path := p.path
				if p.agent.dir != "" && p.agent.dir != path {
					path += " → " + p.agent.dir
				}
				fmt.Printf("      %s — %s\n", printable(path), what)
			}
		}
	}
	fmt.Println()
}

func sessionsToTern(names []string, apply bool) error {
	bin, err := ternBinary()
	if err != nil {
		return err
	}
	t := tern{bin}
	sessions, err := captureForTern()
	if err != nil {
		return err
	}
	// До фильтра по именам: сопоставлению нужны все панели каждого каталога.
	if err = planAgents(sessions); err != nil {
		return err
	}
	if len(names) > 0 {
		kept := sessions[:0]
		for _, s := range sessions {
			if has(s.name, names...) {
				kept = append(kept, s)
			}
		}
		if sessions = kept; len(sessions) != len(names) {
			return errors.New("Такой сессии tmux нет; список: dots sessions list")
		}
	}
	taken, err := t.sessions()
	if err != nil {
		return errors.New("Tern не отвечает: откройте приложение и повторите")
	}
	fresh := []*ternSession{}
	for _, s := range sessions {
		if taken[s.target] != 0 {
			fmt.Printf("%s: такая сессия в Tern уже есть, пропускаю\n", s.target)
		} else {
			fresh = append(fresh, s)
		}
	}
	if len(fresh) == 0 {
		fmt.Println("Переносить нечего.")
		return nil
	}
	if !apply {
		printTernPlan(fresh)
		fmt.Println("Это план. Перенести: dots sessions to-tern --apply")
		return nil
	}
	state, err := captureMuxState()
	if err != nil {
		return err
	}
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM, syscall.SIGHUP)
	defer stop()
	var sizes []ternRatioTab
	var stopped error
	for i, s := range fresh {
		id, err := t.create(s)
		failed := 0
		for _, w := range s.windows {
			for _, p := range w.order {
				if err == nil && ctx.Err() == nil && t.start(p) != nil {
					failed++
					p.agent.run = false
					p.agent.note = "команда не набралась: " + p.agent.command
					p.agent.command = ""
				}
			}
		}
		if ctx.Err() != nil {
			err = errors.New("прервано")
		}
		if err != nil {
			// Недоделанная сессия помешала бы повтору: её имя уже занято.
			if id == 0 {
				if now, e := t.sessions(); e == nil {
					id = now[s.target]
				}
			}
			if id != 0 {
				_ = t.json(nil, "kill", "session", strconv.FormatUint(id, 10))
			}
			stopped = errors.Join(stopped, fmt.Errorf("%s: %w; повторите команду", s.target, err))
			fresh = fresh[:i]
			break
		}
		if failed > 0 {
			stopped = errors.Join(stopped, fmt.Errorf("%s: не запущено агентов: %d", s.target, failed))
		}
		for _, w := range s.windows {
			if w.layout.a != nil {
				sizes = append(sizes, ternRatioTab{w.panes[w.layout.first()].block, w.layout.ratios()})
			}
		}
	}
	if len(sizes) > 0 {
		b, err := jsonBytes(sizes, false)
		if err == nil {
			err = atomicWrite(filepath.Join(ternDataDir(), "ratios.json"), b)
		}
		if err != nil {
			fmt.Fprintln(os.Stderr, "Размеры панелей не сохранены, сплиты останутся равными:", err)
		}
	}
	focusErr := t.focus(fresh, state.ActiveSession)
	printTernPlan(fresh)
	fmt.Println("Сессии tmux не тронуты. Когда всё проверите: tmux kill-server")
	return errors.Join(stopped, focusErr)
}
