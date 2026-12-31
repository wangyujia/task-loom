//go:build windows

package main

import (
	"context"
	"flag"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"os"
	"os/exec"
	"path/filepath"
	"syscall"
	"time"
	"unsafe"

	"github.com/jchv/go-webview2"
)

func main() {
	rootFlag := flag.String("root", "", "tloom 仓库根目录")
	pageFlag := flag.String("url", "http://127.0.0.1:7420/", "本机核心地址")
	flag.Parse()

	page, err := url.Parse(*pageFlag)
	if err != nil || page.Hostname() != "127.0.0.1" || page.Port() == "" {
		exitf("只允许打开 127.0.0.1 上的本机核心地址")
	}
	root, err := repoRoot(*rootFlag)
	if err != nil {
		exitf("%v", err)
	}
	if !isRepoRoot(root) {
		exitf("找不到 tloom 仓库: %s", root)
	}
	if err := ensureCore(root, page); err != nil {
		exitf("%v", err)
	}
	if err := openWindow(root, page.String()); err != nil {
		exitf("%v", err)
	}
}

func repoRoot(flagValue string) (string, error) {
	if flagValue != "" {
		return filepath.Abs(flagValue)
	}
	exe, err := os.Executable()
	if err != nil {
		return "", err
	}
	cwd, _ := os.Getwd()
	return findRepoRoot(filepath.Dir(exe), cwd)
}

func ensureCore(root string, page *url.URL) error {
	health := page.JoinPath("api/health").String()
	if coreHealthy(health) {
		return nil
	}
	wslRoot, err := windowsToWSL(root)
	if err != nil {
		return err
	}
	script := fmt.Sprintf("cd '%s' && exec python3 -m tloom serve --port %s", wslRoot, page.Port())
	cmd := exec.Command("wsl.exe", "-e", "bash", "-lc", script)
	cmd.SysProcAttr = &syscall.SysProcAttr{
		CreationFlags: 0x08000000, // CREATE_NO_WINDOW
		HideWindow:    true,
	}
	if err := cmd.Start(); err != nil {
		return fmt.Errorf("启动编排核心失败: %w", err)
	}
	deadline := time.Now().Add(15 * time.Second)
	for time.Now().Before(deadline) {
		if coreHealthy(health) {
			return nil
		}
		time.Sleep(400 * time.Millisecond)
	}
	return fmt.Errorf("编排核心未能在 %s 启动", health)
}

func coreHealthy(health string) bool {
	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
	defer cancel()
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, health, nil)
	if err != nil {
		return false
	}
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		return false
	}
	defer resp.Body.Close()
	_, _ = io.Copy(io.Discard, resp.Body)
	return resp.StatusCode == http.StatusOK
}

func openWindow(root, page string) error {
	dataPath := filepath.Join(os.Getenv("LOCALAPPDATA"), "tloom-webview2")
	if err := os.MkdirAll(dataPath, 0o755); err != nil {
		return err
	}
	window := webview2.NewWithOptions(webview2.WebViewOptions{
		Debug:     false,
		AutoFocus: true,
		DataPath:  dataPath,
		WindowOptions: webview2.WindowOptions{
			Title:  "tloom",
			Width:  1280,
			Height: 840,
			Center: true,
		},
	})
	if window == nil {
		return fmt.Errorf("WebView2 窗口创建失败，请确认已安装 WebView2 运行时")
	}
	defer window.Destroy()
	applyWindowIcon(window, root)
	applyTitleBarTheme(window, "dark")
	if err := window.Bind("tloomSetTheme", func(theme string) {
		window.Dispatch(func() {
			applyTitleBarTheme(window, theme)
		})
	}); err != nil {
		return err
	}
	if err := window.Bind("taskLoomGuard", func(href string) {
		if href == "" || href == "about:blank" || sameOrigin(page, href) {
			return
		}
		window.Dispatch(func() {
			window.Navigate(page)
		})
	}); err != nil {
		return err
	}
	window.Init(navigationGuard(page))
	window.Navigate(page)
	window.Run()
	return nil
}

func navigationGuard(page string) string {
	return `(function () {
  var allowed = ` + jsString(originOf(page)) + `;
  function allowedURL(value) {
    try { return new URL(value, location.href).origin === allowed; }
    catch (err) { return false; }
  }
  document.addEventListener("click", function (event) {
    var node = event.target;
    while (node && node.tagName !== "A") node = node.parentElement;
    if (!node || !node.href || allowedURL(node.href)) return;
    event.preventDefault();
  }, true);
  window.open = function (url) {
    if (typeof url === "string" && allowedURL(url)) location.href = url;
    return null;
  };
  setInterval(function () {
    if (window.taskLoomGuard) window.taskLoomGuard(location.href);
  }, 300);
})();`
}

func applyWindowIcon(window webview2.WebView, root string) {
	hwnd := uintptr(window.Window())
	if hwnd == 0 {
		return
	}
	icoPath := filepath.Join(root, "client", "icon.ico")
	pathPtr, err := syscall.UTF16PtrFromString(icoPath)
	if err != nil {
		return
	}
	user32 := syscall.NewLazyDLL("user32.dll")
	loadImage := user32.NewProc("LoadImageW")
	sendMessage := user32.NewProc("SendMessageW")
	const (
		imageIcon      = 1
		lrLoadFromFile = 0x0010
		lrDefaultSize  = 0x0040
		wmSetIcon      = 0x0080
		iconSmall      = 0
		iconBig        = 1
	)
	icon, _, _ := loadImage.Call(0, uintptr(unsafe.Pointer(pathPtr)), imageIcon, 0, 0, lrLoadFromFile|lrDefaultSize)
	if icon == 0 {
		return
	}
	_, _, _ = sendMessage.Call(hwnd, wmSetIcon, iconBig, icon)
	_, _, _ = sendMessage.Call(hwnd, wmSetIcon, iconSmall, icon)
}

func applyTitleBarTheme(window webview2.WebView, theme string) {
	hwnd := uintptr(window.Window())
	if hwnd == 0 {
		return
	}
	light := theme == "light"
	darkMode := int32(1)
	caption := uint32(0x003b291e) // #1e293b
	text := uint32(0x00fcfaf8)    // #f8fafc
	if light {
		darkMode = 0
		caption = 0x00ffffff // #ffffff
		text = 0x002a170f    // #0f172a
	}
	dwmapi := syscall.NewLazyDLL("dwmapi.dll")
	setAttr := dwmapi.NewProc("DwmSetWindowAttribute")
	_, _, _ = setAttr.Call(hwnd, 20, uintptr(unsafe.Pointer(&darkMode)), 4)
	_, _, _ = setAttr.Call(hwnd, 35, uintptr(unsafe.Pointer(&caption)), 4)
	_, _, _ = setAttr.Call(hwnd, 36, uintptr(unsafe.Pointer(&text)), 4)
}

func originOf(page string) string {
	parsed, err := url.Parse(page)
	if err != nil {
		return ""
	}
	return parsed.Scheme + "://" + parsed.Host
}

func jsString(value string) string {
	out := `"`
	for _, r := range value {
		switch r {
		case '\\', '"':
			out += `\` + string(r)
		case '\n':
			out += `\n`
		default:
			out += string(r)
		}
	}
	return out + `"`
}

func exitf(format string, args ...any) {
	msg := fmt.Sprintf(format, args...)
	fmt.Fprintf(os.Stderr, "%s\n", msg)
	alert(msg)
	os.Exit(1)
}

func alert(msg string) {
	text, err := syscall.UTF16PtrFromString(msg)
	if err != nil {
		return
	}
	title, err := syscall.UTF16PtrFromString("tloom")
	if err != nil {
		return
	}
	user32 := syscall.NewLazyDLL("user32.dll")
	messageBox := user32.NewProc("MessageBoxW")
	_, _, _ = messageBox.Call(
		0,
		uintptr(unsafe.Pointer(text)),
		uintptr(unsafe.Pointer(title)),
		0x10,
	)
}
