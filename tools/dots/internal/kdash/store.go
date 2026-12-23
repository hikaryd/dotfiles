package kdash

import (
	"bytes"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"os"
	"path/filepath"
	"slices"
	"sort"
	"strings"
	"syscall"

	"go.yaml.in/yaml/v3"
)

var defaultEnvs = []string{"dev", "stage", "preprod", "prod"}

var reservedNames = map[string]bool{
	"all":      true,
	"all+prod": true,
	"setup":    true,
	"status":   true,
	"help":     true,
	"add":      true,
	"+new":     true,
}

type Store struct {
	Version      int           `yaml:"version"`
	Environments []Environment `yaml:"environments"`
}

type Environment struct {
	Name       string `yaml:"name" json:"name"`
	Kubeconfig string `yaml:"kubeconfig" json:"kubeconfig"`
	Context    string `yaml:"context" json:"context"`
	Namespace  string `yaml:"namespace,omitempty" json:"namespace,omitempty"`
	Protected  bool   `yaml:"protected,omitempty" json:"protected,omitempty"`
}

func (e Environment) IsProtected() bool {
	return e.Protected || e.Name == "prod"
}

type ContextInfo struct {
	Name      string
	Cluster   string
	User      string
	Namespace string
}

type KubeconfigDoc struct {
	Path           string
	CurrentContext string
	Contexts       []ContextInfo
	Clusters       map[string]*yaml.Node
	Users          map[string]*yaml.Node
}

type DiscoveredFile struct {
	Path     string
	Contexts int
}

func ConfigPath() (string, error) {
	if base := os.Getenv("XDG_CONFIG_HOME"); base != "" {
		return filepath.Join(base, "dots", "kdash-envs.yaml"), nil
	}
	home, err := os.UserHomeDir()
	if err != nil {
		return "", err
	}
	return filepath.Join(home, ".config", "dots", "kdash-envs.yaml"), nil
}

func ValidEnvName(name string) bool {
	if len(name) == 0 || len(name) > 32 || reservedNames[name] {
		return false
	}
	for i := 0; i < len(name); i++ {
		c := name[i]
		ok := (c >= 'a' && c <= 'z') || (c >= '0' && c <= '9') || ((c == '-' || c == '_') && i > 0 && i+1 < len(name))
		if !ok {
			return false
		}
	}
	return true
}

func ValidNamespace(ns string) bool {
	if ns == "" {
		return true
	}
	if len(ns) > 63 {
		return false
	}
	for i := 0; i < len(ns); i++ {
		c := ns[i]
		ok := (c >= 'a' && c <= 'z') || (c >= '0' && c <= '9') || (c == '-' && i > 0 && i+1 < len(ns))
		if !ok {
			return false
		}
	}
	return true
}

func openNoFollowRead(path string) (*os.File, error) {
	fd, err := syscall.Open(path, syscall.O_RDONLY|syscall.O_NOFOLLOW|syscall.O_NONBLOCK, 0)
	if err != nil {
		return nil, err
	}
	return os.NewFile(uintptr(fd), path), nil
}

func checkPrivateDir(dir string, requireMode bool) error {
	info, err := os.Lstat(dir)
	if errors.Is(err, os.ErrNotExist) {
		return nil
	}
	if err != nil {
		return fmt.Errorf("cannot access %s: %w", dir, err)
	}
	if info.Mode()&os.ModeSymlink != 0 || !info.IsDir() {
		return fmt.Errorf("config directory must not be a symlink: %s", dir)
	}
	if requireMode && info.Mode().Perm()&0o077 != 0 {
		return fmt.Errorf("config directory must have 0700 permissions: %s", dir)
	}
	return nil
}

const maxConfigBytes = 2 * 1024 * 1024
const maxClonedNodes = 100_000

func LoadStore() (*Store, error) {
	path, err := ConfigPath()
	if err != nil {
		return nil, err
	}
	if err := checkPrivateDir(filepath.Dir(path), false); err != nil {
		return nil, err
	}
	f, err := openNoFollowRead(path)
	if errors.Is(err, syscall.ENOENT) {
		return &Store{Version: 1}, nil
	}
	if errors.Is(err, syscall.ELOOP) {
		return nil, fmt.Errorf("config must be a regular file: %s", path)
	}
	if err != nil {
		return nil, fmt.Errorf("cannot read %s: %w", path, err)
	}
	defer f.Close()
	info, err := f.Stat()
	if err != nil {
		return nil, fmt.Errorf("cannot read %s: %w", path, err)
	}
	if !info.Mode().IsRegular() {
		return nil, fmt.Errorf("config must be a regular file: %s", path)
	}
	if info.Size() > maxConfigBytes {
		return nil, fmt.Errorf("config file too large: %s", path)
	}
	data, err := io.ReadAll(io.LimitReader(f, maxConfigBytes+1))
	if err != nil {
		return nil, fmt.Errorf("cannot read %s: %w", path, err)
	}
	if len(data) > maxConfigBytes {
		return nil, fmt.Errorf("config file too large: %s", path)
	}
	if len(bytes.TrimSpace(data)) == 0 {
		return &Store{Version: 1}, nil
	}
	var store Store
	if err := yaml.Unmarshal(data, &store); err != nil {
		return nil, fmt.Errorf("invalid config YAML: %s", path)
	}
	if store.Version == 0 {
		store.Version = 1
	}
	if store.Version != 1 {
		return nil, fmt.Errorf("unsupported config version %d in %s", store.Version, path)
	}
	seen := map[string]bool{}
	for i := range store.Environments {
		e := &store.Environments[i]
		if !ValidEnvName(e.Name) {
			return nil, fmt.Errorf("invalid environment name in %s", path)
		}
		if seen[e.Name] {
			return nil, fmt.Errorf("duplicate environment %q in %s", e.Name, path)
		}
		seen[e.Name] = true
		if e.Name == "prod" {
			e.Protected = true
		}
		if !ValidNamespace(e.Namespace) {
			return nil, fmt.Errorf("invalid namespace for %s in %s", e.Name, path)
		}
		if e.Kubeconfig == "" || !filepath.IsAbs(e.Kubeconfig) || e.Context == "" {
			return nil, fmt.Errorf("incomplete binding for %s in %s", e.Name, path)
		}
	}
	return &store, nil
}

func SaveStore(store *Store) error {
	path, err := ConfigPath()
	if err != nil {
		return err
	}
	dir := filepath.Dir(path)
	if err := checkPrivateDir(dir, true); err != nil {
		return err
	}
	if _, err := os.Lstat(dir); errors.Is(err, os.ErrNotExist) {
		if err := os.MkdirAll(filepath.Dir(dir), 0o755); err != nil {
			return err
		}
		if err := os.Mkdir(dir, 0o700); err != nil && !errors.Is(err, os.ErrExist) {
			return err
		}
		if err := checkPrivateDir(dir, true); err != nil {
			return err
		}
	}
	if info, err := os.Lstat(path); err == nil {
		if !info.Mode().IsRegular() {
			return fmt.Errorf("refusing to overwrite non-regular file: %s", path)
		}
	} else if !errors.Is(err, os.ErrNotExist) {
		return err
	}
	out := Store{Version: 1, Environments: make([]Environment, len(store.Environments))}
	for i, env := range store.Environments {
		if env.Name == "prod" {
			env.Protected = true
		}
		out.Environments[i] = env
	}
	data, err := yaml.Marshal(&out)
	if err != nil {
		return errors.New("cannot serialize kdash environment config")
	}
	tmp, err := os.CreateTemp(dir, ".kdash-envs-*.tmp")
	if err != nil {
		return err
	}
	tmpPath := tmp.Name()
	ok := false
	defer func() {
		if !ok {
			_ = os.Remove(tmpPath)
		}
	}()
	if err := tmp.Chmod(0o600); err != nil {
		_ = tmp.Close()
		return err
	}
	if _, err := tmp.Write(data); err != nil {
		_ = tmp.Close()
		return err
	}
	if err := tmp.Sync(); err != nil {
		_ = tmp.Close()
		return err
	}
	if err := tmp.Close(); err != nil {
		return err
	}
	if err := checkPrivateDir(dir, true); err != nil {
		return err
	}
	if info, err := os.Lstat(path); err == nil && !info.Mode().IsRegular() {
		return fmt.Errorf("refusing to overwrite non-regular file: %s", path)
	}
	if err := os.Rename(tmpPath, path); err != nil {
		return err
	}
	ok = true
	return nil
}

func (s *Store) Find(name string) (Environment, bool) {
	for _, env := range s.Environments {
		if env.Name == name {
			return env, true
		}
	}
	return Environment{}, false
}

func (s *Store) Upsert(env Environment) {
	if env.Name == "prod" {
		env.Protected = true
	}
	for i := range s.Environments {
		if s.Environments[i].Name == env.Name {
			s.Environments[i] = env
			return
		}
	}
	s.Environments = append(s.Environments, env)
}

func (s *Store) Remove(name string) bool {
	for i, env := range s.Environments {
		if env.Name == name {
			s.Environments = append(s.Environments[:i], s.Environments[i+1:]...)
			return true
		}
	}
	return false
}

// OrderedSlots возвращает стандартные dev/stage/preprod/prod, затем пользовательские.
func (s *Store) OrderedSlots() []string {
	slots := append([]string(nil), defaultEnvs...)
	var custom []string
	for _, env := range s.Environments {
		if !slices.Contains(defaultEnvs, env.Name) {
			custom = append(custom, env.Name)
		}
	}
	sort.Strings(custom)
	return append(slots, custom...)
}

func (s *Store) OrderedConfigured(includeProtected bool) []Environment {
	byName := make(map[string]Environment, len(s.Environments))
	for _, env := range s.Environments {
		byName[env.Name] = env
	}
	var result []Environment
	for _, name := range s.OrderedSlots() {
		env, ok := byName[name]
		if !ok {
			continue
		}
		if !includeProtected && env.IsProtected() {
			continue
		}
		result = append(result, env)
	}
	return result
}

func ExpandPath(raw string) (string, error) {
	raw = strings.TrimSpace(raw)
	if raw == "" {
		return "", errors.New("путь не указан")
	}
	if raw == "~" || strings.HasPrefix(raw, "~/") {
		home, err := os.UserHomeDir()
		if err != nil {
			return "", err
		}
		if raw == "~" {
			raw = home
		} else {
			raw = filepath.Join(home, raw[2:])
		}
	}
	return filepath.Abs(raw)
}

func InspectKubeconfig(path string) (*KubeconfigDoc, error) {
	abs, err := ExpandPath(path)
	if err != nil {
		return nil, err
	}
	info, err := os.Stat(abs)
	if err != nil {
		return nil, fmt.Errorf("не удалось открыть %s", abs)
	}
	if !info.Mode().IsRegular() {
		return nil, fmt.Errorf("не обычный файл: %s", abs)
	}
	if info.Size() > 16*1024*1024 {
		return nil, fmt.Errorf("файл слишком большой: %s", abs)
	}
	data, err := os.ReadFile(abs)
	if err != nil {
		return nil, fmt.Errorf("не удалось прочитать %s", abs)
	}
	var root yaml.Node
	if err := yaml.Unmarshal(data, &root); err != nil {
		return nil, fmt.Errorf("некорректный YAML в %s", abs)
	}
	mapping := docMapping(&root)
	if mapping == nil {
		return nil, fmt.Errorf("пустой или некорректный kubeconfig: %s", abs)
	}
	doc := &KubeconfigDoc{
		Path:           abs,
		CurrentContext: mapString(mapping, "current-context"),
		Clusters:       map[string]*yaml.Node{},
		Users:          map[string]*yaml.Node{},
	}
	if clusters := mapValue(mapping, "clusters"); clusters != nil && clusters.Kind == yaml.SequenceNode {
		for _, item := range clusters.Content {
			item = deref(item)
			if item == nil || item.Kind != yaml.MappingNode {
				continue
			}
			name := mapString(item, "name")
			body := mapValue(item, "cluster")
			if name != "" && body != nil && body.Kind == yaml.MappingNode {
				if _, exists := doc.Clusters[name]; !exists {
					doc.Clusters[name] = body
				}
			}
		}
	}
	if users := mapValue(mapping, "users"); users != nil && users.Kind == yaml.SequenceNode {
		for _, item := range users.Content {
			item = deref(item)
			if item == nil || item.Kind != yaml.MappingNode {
				continue
			}
			name := mapString(item, "name")
			body := mapValue(item, "user")
			if name != "" && body != nil && body.Kind == yaml.MappingNode {
				if _, exists := doc.Users[name]; !exists {
					doc.Users[name] = body
				}
			}
		}
	}
	if contexts := mapValue(mapping, "contexts"); contexts != nil && contexts.Kind == yaml.SequenceNode {
		for _, item := range contexts.Content {
			item = deref(item)
			if item == nil || item.Kind != yaml.MappingNode {
				continue
			}
			name := mapString(item, "name")
			body := mapValue(item, "context")
			if name == "" || body == nil || body.Kind != yaml.MappingNode {
				continue
			}
			doc.Contexts = append(doc.Contexts, ContextInfo{
				Name:      name,
				Cluster:   mapString(body, "cluster"),
				User:      mapString(body, "user"),
				Namespace: mapString(body, "namespace"),
			})
		}
	}
	return doc, nil
}

func DiscoverKubeconfigs(store *Store) []DiscoveredFile {
	var candidates []string
	seen := map[string]bool{}
	add := func(p string) {
		abs, err := ExpandPath(p)
		if err != nil || seen[abs] {
			return
		}
		seen[abs] = true
		candidates = append(candidates, abs)
	}
	if store != nil {
		for _, env := range store.Environments {
			add(env.Kubeconfig)
		}
	}
	if raw := os.Getenv("KUBECONFIG"); raw != "" {
		for _, p := range filepath.SplitList(raw) {
			if p != "" {
				add(p)
			}
		}
	}
	if home, err := os.UserHomeDir(); err == nil {
		kubeDir := filepath.Join(home, ".kube")
		add(filepath.Join(kubeDir, "config"))
		scanDir(kubeDir, 1, add)
	}
	var discovered []DiscoveredFile
	for _, path := range candidates {
		doc, err := InspectKubeconfig(path)
		if err != nil || len(doc.Contexts) == 0 {
			continue
		}
		discovered = append(discovered, DiscoveredFile{
			Path:     doc.Path,
			Contexts: len(doc.Contexts),
		})
	}
	return discovered
}

func scanDir(dir string, depth int, add func(string)) {
	entries, err := os.ReadDir(dir)
	if err != nil {
		return
	}
	for _, entry := range entries {
		name := entry.Name()
		if strings.HasPrefix(name, ".") || name == "cache" || name == "http-cache" {
			continue
		}
		full := filepath.Join(dir, name)
		if entry.IsDir() {
			if depth > 0 {
				scanDir(full, depth-1, add)
			}
			continue
		}
		info, err := entry.Info()
		if err != nil || !info.Mode().IsRegular() || info.Size() == 0 || info.Size() > 2*1024*1024 {
			continue
		}
		add(full)
	}
}

func BuildDocument(envs []Environment) ([]byte, error) {
	if len(envs) == 0 {
		return nil, errors.New("нет настроенных окружений")
	}
	cache := map[string]*KubeconfigDoc{}
	clustersSeq := &yaml.Node{Kind: yaml.SequenceNode}
	usersSeq := &yaml.Node{Kind: yaml.SequenceNode}
	contextsSeq := &yaml.Node{Kind: yaml.SequenceNode}

	for idx, env := range envs {
		if !ValidEnvName(env.Name) {
			return nil, fmt.Errorf("некорректное имя окружения: %s", env.Name)
		}
		if !ValidNamespace(env.Namespace) {
			return nil, fmt.Errorf("некорректный namespace у %s", env.Name)
		}
		doc, ok := cache[env.Kubeconfig]
		if !ok {
			var err error
			doc, err = InspectKubeconfig(env.Kubeconfig)
			if err != nil {
				return nil, fmt.Errorf("%s: %w", env.Name, err)
			}
			cache[env.Kubeconfig] = doc
		}
		var matched *ContextInfo
		for i := range doc.Contexts {
			if doc.Contexts[i].Name == env.Context {
				matched = &doc.Contexts[i]
				break
			}
		}
		if matched == nil {
			return nil, fmt.Errorf("%s: контекст %q не найден в %s", env.Name, env.Context, env.Kubeconfig)
		}
		clusterNode := doc.Clusters[matched.Cluster]
		if clusterNode == nil {
			return nil, fmt.Errorf("%s: кластер %q не найден в %s", env.Name, matched.Cluster, env.Kubeconfig)
		}
		baseDir := filepath.Dir(doc.Path)
		budget := maxClonedNodes
		clusterClone, err := cloneNode(clusterNode, 0, &budget)
		if err != nil {
			return nil, fmt.Errorf("%s: %w", env.Name, err)
		}
		if err := resolveRelativeField(clusterClone, "certificate-authority", baseDir); err != nil {
			return nil, fmt.Errorf("%s: %w", env.Name, err)
		}
		// Уникальный префикс по индексу исключает коллизии одноимённых кластеров/пользователей из разных файлов.
		clusterAlias := fmt.Sprintf("e%d-%s", idx, env.Name)
		clustersSeq.Content = append(clustersSeq.Content, namedNode(clusterAlias, "cluster", clusterClone))

		ctxMap := &yaml.Node{Kind: yaml.MappingNode}
		setStringField(ctxMap, "cluster", clusterAlias)
		if matched.User != "" {
			userNode := doc.Users[matched.User]
			if userNode == nil {
				return nil, fmt.Errorf("%s: пользователь %q не найден в %s", env.Name, matched.User, env.Kubeconfig)
			}
			userClone, err := cloneNode(userNode, 0, &budget)
			if err != nil {
				return nil, fmt.Errorf("%s: %w", env.Name, err)
			}
			for _, key := range []string{"client-certificate", "client-key", "tokenFile"} {
				if err := resolveRelativeField(userClone, key, baseDir); err != nil {
					return nil, fmt.Errorf("%s: %w", env.Name, err)
				}
			}
			if err := resolveExecCommand(userClone, baseDir); err != nil {
				return nil, fmt.Errorf("%s: %w", env.Name, err)
			}
			usersSeq.Content = append(usersSeq.Content, namedNode(clusterAlias, "user", userClone))
			setStringField(ctxMap, "user", clusterAlias)
		}
		if env.Namespace != "" {
			setStringField(ctxMap, "namespace", env.Namespace)
		}
		contextsSeq.Content = append(contextsSeq.Content, namedNode(env.Name, "context", ctxMap))
	}

	rootMap := &yaml.Node{Kind: yaml.MappingNode}
	setStringField(rootMap, "apiVersion", "v1")
	setStringField(rootMap, "kind", "Config")
	rootMap.Content = append(rootMap.Content,
		scalar("preferences"), &yaml.Node{Kind: yaml.MappingNode},
		scalar("current-context"), scalar(envs[0].Name),
		scalar("clusters"), clustersSeq,
		scalar("users"), usersSeq,
		scalar("contexts"), contextsSeq,
	)
	var buf bytes.Buffer
	enc := yaml.NewEncoder(&buf)
	enc.SetIndent(2)
	if err := enc.Encode(&yaml.Node{Kind: yaml.DocumentNode, Content: []*yaml.Node{rootMap}}); err != nil {
		return nil, errors.New("не удалось собрать временный kubeconfig")
	}
	if err := enc.Close(); err != nil {
		return nil, errors.New("не удалось собрать временный kubeconfig")
	}
	return buf.Bytes(), nil
}

func WriteTempKubeconfig(data []byte) (string, string, error) {
	dir, err := os.MkdirTemp("", "dots-kdash-*")
	if err != nil {
		return "", "", err
	}
	cleanup := true
	defer func() {
		if cleanup {
			_ = os.RemoveAll(dir)
		}
	}()
	if err := os.Chmod(dir, 0o700); err != nil {
		return "", "", err
	}
	path := filepath.Join(dir, "kubeconfig.yaml")
	f, err := os.OpenFile(path, os.O_WRONLY|os.O_CREATE|os.O_EXCL, 0o600)
	if err != nil {
		return "", "", err
	}
	if _, err := f.Write(data); err != nil {
		_ = f.Close()
		return "", "", err
	}
	if err := f.Sync(); err != nil {
		_ = f.Close()
		return "", "", err
	}
	if err := f.Close(); err != nil {
		return "", "", err
	}
	cleanup = false
	return dir, path, nil
}

func deref(n *yaml.Node) *yaml.Node {
	for depth := 0; n != nil && n.Kind == yaml.AliasNode; depth++ {
		if depth >= 32 {
			return nil
		}
		n = n.Alias
	}
	return n
}

func docMapping(root *yaml.Node) *yaml.Node {
	if root == nil {
		return nil
	}
	if root.Kind == yaml.DocumentNode && len(root.Content) > 0 {
		root = root.Content[0]
	}
	root = deref(root)
	if root != nil && root.Kind == yaml.MappingNode {
		return root
	}
	return nil
}

func isMergeKey(k *yaml.Node) bool {
	k = deref(k)
	return k != nil && k.Kind == yaml.ScalarNode && (k.Tag == "!!merge" || (k.Tag != "!!null" && k.Value == "<<"))
}

func mapValue(m *yaml.Node, key string) *yaml.Node {
	return mapValueDepth(m, key, 0)
}

func mapValueDepth(m *yaml.Node, key string, depth int) *yaml.Node {
	if depth > 32 {
		return nil
	}
	m = deref(m)
	if m == nil || m.Kind != yaml.MappingNode {
		return nil
	}
	var merged []*yaml.Node
	for i := 0; i+1 < len(m.Content); i += 2 {
		k := deref(m.Content[i])
		if isMergeKey(k) {
			v := deref(m.Content[i+1])
			if v == nil {
				continue
			}
			if v.Kind == yaml.MappingNode {
				merged = append(merged, v)
			} else if v.Kind == yaml.SequenceNode {
				for _, elem := range v.Content {
					if elem = deref(elem); elem != nil && elem.Kind == yaml.MappingNode {
						merged = append(merged, elem)
					}
				}
			}
			continue
		}
		if k != nil && k.Kind == yaml.ScalarNode && k.Tag != "!!null" && k.Value == key {
			return deref(m.Content[i+1])
		}
	}
	for _, src := range merged {
		if found := mapValueDepth(src, key, depth+1); found != nil {
			return found
		}
	}
	return nil
}

func mapString(m *yaml.Node, key string) string {
	v := mapValue(m, key)
	if v == nil || v.Kind != yaml.ScalarNode || v.Tag == "!!null" {
		return ""
	}
	return v.Value
}

func scalar(value string) *yaml.Node {
	return &yaml.Node{Kind: yaml.ScalarNode, Tag: "!!str", Value: value}
}

func setStringField(m *yaml.Node, key, value string) {
	m.Content = append(m.Content, scalar(key), scalar(value))
}

func namedNode(name, bodyKey string, body *yaml.Node) *yaml.Node {
	return &yaml.Node{
		Kind: yaml.MappingNode,
		Content: []*yaml.Node{
			scalar("name"), scalar(name),
			scalar(bodyKey), body,
		},
	}
}

// Разворачиваем YAML-алиасы и merge-ключи '<<' с бюджетом узлов (защита от alias bomb),
// чтобы изолированный kubeconfig был самодостаточным и все относительные пути разрешились.
func cloneNode(n *yaml.Node, depth int, budget *int) (*yaml.Node, error) {
	if n == nil {
		return nil, nil
	}
	if depth > 64 {
		return nil, errors.New("слишком глубокий или циклический YAML в kubeconfig")
	}
	*budget--
	if *budget < 0 {
		return nil, errors.New("слишком большой YAML после раскрытия ссылок в kubeconfig")
	}
	if n.Kind == yaml.AliasNode {
		if n.Alias == nil {
			return nil, errors.New("битый YAML alias в kubeconfig")
		}
		return cloneNode(n.Alias, depth+1, budget)
	}
	cp := *n
	cp.Anchor = ""
	cp.Alias = nil
	if n.Kind == yaml.MappingNode {
		directKeys := map[string]bool{}
		var direct []*yaml.Node
		var merged []*yaml.Node
		for i := 0; i+1 < len(n.Content); i += 2 {
			k := deref(n.Content[i])
			if isMergeKey(k) {
				v := deref(n.Content[i+1])
				if v != nil && v.Kind == yaml.MappingNode {
					merged = append(merged, v)
				} else if v != nil && v.Kind == yaml.SequenceNode {
					for _, elem := range v.Content {
						if elem = deref(elem); elem != nil && elem.Kind == yaml.MappingNode {
							merged = append(merged, elem)
						}
					}
				}
				continue
			}
			ck, err := cloneNode(n.Content[i], depth+1, budget)
			if err != nil {
				return nil, err
			}
			cv, err := cloneNode(n.Content[i+1], depth+1, budget)
			if err != nil {
				return nil, err
			}
			if ck != nil && ck.Kind == yaml.ScalarNode && ck.Tag != "!!null" {
				directKeys[ck.Value] = true
			}
			direct = append(direct, ck, cv)
		}
		cp.Content = direct
		for _, src := range merged {
			expanded, err := cloneNode(src, depth+1, budget)
			if err != nil {
				return nil, err
			}
			if expanded == nil || expanded.Kind != yaml.MappingNode {
				continue
			}
			for i := 0; i+1 < len(expanded.Content); i += 2 {
				mk := expanded.Content[i]
				if mk != nil && mk.Kind == yaml.ScalarNode && mk.Tag != "!!null" {
					if directKeys[mk.Value] {
						continue
					}
					directKeys[mk.Value] = true
				}
				cp.Content = append(cp.Content, mk, expanded.Content[i+1])
			}
		}
		return &cp, nil
	}
	if len(n.Content) > 0 {
		cp.Content = make([]*yaml.Node, len(n.Content))
		for i, child := range n.Content {
			cloned, err := cloneNode(child, depth+1, budget)
			if err != nil {
				return nil, err
			}
			cp.Content[i] = cloned
		}
	}
	return &cp, nil
}

func resolveRelativeField(m *yaml.Node, key, baseDir string) error {
	v := mapValue(m, key)
	if v == nil || v.Kind != yaml.ScalarNode || v.Tag == "!!null" || v.Value == "" {
		return nil
	}
	if !filepath.IsAbs(v.Value) {
		abs, err := filepath.Abs(filepath.Join(baseDir, v.Value))
		if err != nil {
			return err
		}
		v.Value = abs
	}
	return nil
}

func resolveExecCommand(user *yaml.Node, baseDir string) error {
	execNode := mapValue(user, "exec")
	if execNode == nil || execNode.Kind != yaml.MappingNode {
		return nil
	}
	cmdNode := mapValue(execNode, "command")
	if cmdNode == nil || cmdNode.Kind != yaml.ScalarNode || cmdNode.Tag == "!!null" || cmdNode.Value == "" {
		return nil
	}
	// Голое имя бинарника ищется в PATH; относительно kubeconfig разрешаем только явные пути с '/'.
	if strings.ContainsRune(cmdNode.Value, os.PathSeparator) && !filepath.IsAbs(cmdNode.Value) {
		abs, err := filepath.Abs(filepath.Join(baseDir, cmdNode.Value))
		if err != nil {
			return err
		}
		cmdNode.Value = abs
	}
	return nil
}

func CheckEnvReady(env Environment, cache map[string]*KubeconfigDoc) error {
	doc, ok := cache[env.Kubeconfig]
	if !ok {
		var err error
		doc, err = InspectKubeconfig(env.Kubeconfig)
		if err != nil {
			return err
		}
		cache[env.Kubeconfig] = doc
	}
	for _, ctx := range doc.Contexts {
		if ctx.Name != env.Context {
			continue
		}
		if doc.Clusters[ctx.Cluster] == nil {
			return fmt.Errorf("кластер %q не найден", ctx.Cluster)
		}
		if ctx.User != "" && doc.Users[ctx.User] == nil {
			return fmt.Errorf("пользователь %q не найден", ctx.User)
		}
		return nil
	}
	return fmt.Errorf("контекст %q не найден", env.Context)
}

func isRegularFile(path string) bool {
	info, err := os.Stat(path)
	return err == nil && info.Mode().IsRegular() && info.Mode().Perm()&fs.FileMode(0o111) != 0
}
