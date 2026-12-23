package setup

import (
	"errors"
	"os"
)

func regularOptional(p string) ([]byte, error) {
	i, e := os.Lstat(p)
	if os.IsNotExist(e) {
		return nil, nil
	}
	if e != nil {
		return nil, e
	}
	if !i.Mode().IsRegular() {
		return nil, errors.New("expected a regular configuration file")
	}
	return os.ReadFile(p)
}
