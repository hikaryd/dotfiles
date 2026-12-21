// dots-tools — общий бинарник для команд-псевдонимов dots.
package main

import (
	"fmt"
	"os"
	"path/filepath"

	"dots/native/internal/agents"
	"dots/native/internal/bootstrap"
	"dots/native/internal/desktop"
	"dots/native/internal/kdash"
	"dots/native/internal/palette"
	"dots/native/internal/proxy"
	"dots/native/internal/setup"
	"dots/native/internal/uicli"
	"dots/native/internal/vpn"
)

// Задаёт скрипт сборки; DOTS_ROOT переопределяет, если checkout перенесён.
var defaultRoot string

func repositoryRoot() string {
	if root := os.Getenv("DOTS_ROOT"); root != "" {
		return root
	}
	if defaultRoot != "" {
		return defaultRoot
	}
	home, err := os.UserHomeDir()
	if err != nil {
		return "."
	}
	return filepath.Join(home, "dots")
}

func dispatch(root, name string, args []string) int {
	name = filepath.Base(name)
	switch name {
	case "dots":
		return desktop.Run(root, args)
	case "dots-nu":
		return desktop.Run(root, append([]string{"nu"}, args...))
	case "ai_helper":
		return agents.Run(append([]string{"ai"}, args...))
	case "dots-vpn":
		return runVPN(args)
	case "kd":
		return kdash.Run(args)
	}
	if len(args) == 0 || args[0] == "-h" || args[0] == "--help" || args[0] == "help" {
		fmt.Println("Использование: dots-tools desktop|setup|agents|proxy|palette|vpn|kdash|ui <команда> [аргументы]")
		fmt.Println("Псевдонимы: dots, dots-nu, ai_helper, dots-vpn, kd")
		return 0
	}
	switch args[0] {
	case "ui":
		return uicli.Run(args[1:])
	case "desktop":
		return desktop.Run(root, args[1:])
	case "setup":
		return setup.Run(root, args[1:])
	case "agents":
		return agents.Run(args[1:])
	case "proxy":
		return proxy.Run(args[1:])
	case "palette":
		return palette.Run(root, args[1:])
	case "vpn":
		return runVPN(args[1:])
	case "kdash":
		return kdash.Run(args[1:])
	default:
		fmt.Fprintf(os.Stderr, "dots-tools: неизвестная группа %q\n", args[0])
		return 2
	}
}

func runVPN(args []string) int {
	if len(args) > 0 && (args[0] == "awg-params" || args[0] == "tuning-env") {
		return bootstrap.RunVPNHelper(args)
	}
	return vpn.Run(args)
}

func main() {
	os.Exit(dispatch(repositoryRoot(), os.Args[0], os.Args[1:]))
}
