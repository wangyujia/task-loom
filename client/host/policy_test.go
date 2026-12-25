package main

import (
	"os"
	"path/filepath"
	"testing"
)

func TestSameOrigin(t *testing.T) {
	page := "http://127.0.0.1:7420/"
	if !sameOrigin(page, "http://127.0.0.1:7420/api/health") {
		t.Fatal("本机接口应允许")
	}
	if sameOrigin(page, "https://127.0.0.1:7420/") {
		t.Fatal("协议不同应拒绝")
	}
	if sameOrigin(page, "http://127.0.0.1:7421/") {
		t.Fatal("端口不同应拒绝")
	}
	if sameOrigin(page, "http://example.com/") {
		t.Fatal("外站应拒绝")
	}
}

func TestFindRepoRoot(t *testing.T) {
	root := t.TempDir()
	if err := os.MkdirAll(filepath.Join(root, "task_loom"), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll(filepath.Join(root, "client", "host"), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(root, "task_loom", "__main__.py"), []byte(""), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(root, "client", "index.html"), []byte(""), 0o644); err != nil {
		t.Fatal(err)
	}
	got, err := findRepoRoot(filepath.Join(root, "client", "host"))
	if err != nil {
		t.Fatal(err)
	}
	if got != root {
		t.Fatalf("got %s", got)
	}
}

func TestWindowsToWSL(t *testing.T) {
	got, err := windowsToWSL(`C:\code\task-loom`)
	if err != nil {
		t.Fatal(err)
	}
	if got != "/mnt/c/code/task-loom" {
		t.Fatalf("got %s", got)
	}
}
