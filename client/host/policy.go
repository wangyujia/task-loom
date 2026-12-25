package main

import (
	"errors"
	"net/url"
	"os"
	"path/filepath"
	"strings"
)

var errRepoNotFound = errors.New("找不到 task-loom 仓库")

func sameOrigin(page, target string) bool {
	base, err := url.Parse(page)
	if err != nil || base.Hostname() == "" {
		return false
	}
	next, err := url.Parse(target)
	if err != nil || next.Hostname() == "" {
		return false
	}
	return strings.EqualFold(base.Scheme, next.Scheme) &&
		strings.EqualFold(base.Host, next.Host)
}

func isRepoRoot(dir string) bool {
	if _, err := os.Stat(filepath.Join(dir, "task_loom", "__main__.py")); err != nil {
		return false
	}
	if _, err := os.Stat(filepath.Join(dir, "client", "index.html")); err != nil {
		return false
	}
	return true
}

func findRepoRoot(starts ...string) (string, error) {
	for _, start := range starts {
		if start == "" {
			continue
		}
		dir, err := filepath.Abs(start)
		if err != nil {
			continue
		}
		for {
			if isRepoRoot(dir) {
				return dir, nil
			}
			parent := filepath.Dir(dir)
			if parent == dir {
				break
			}
			dir = parent
		}
	}
	return "", errRepoNotFound
}

func windowsToWSL(path string) (string, error) {
	cleaned := filepath.Clean(path)
	vol := filepath.VolumeName(cleaned)
	if len(vol) < 2 || vol[1] != ':' {
		return "", errNotWindowsPath
	}
	rest := strings.TrimPrefix(cleaned, vol)
	rest = strings.TrimPrefix(rest, `\`)
	rest = strings.ReplaceAll(rest, `\`, "/")
	if rest == "" {
		return "/mnt/" + strings.ToLower(vol[:1]), nil
	}
	return "/mnt/" + strings.ToLower(vol[:1]) + "/" + rest, nil
}
