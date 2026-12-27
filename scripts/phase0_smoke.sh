#!/usr/bin/env bash
# Phase 0 evidence collector for V1 / V2 / V3 / V6 and D2 CLI probes.
# Usage: bash scripts/phase0_smoke.sh [--keep]
#   --keep  保留 V6 在 C:\code 与 C:\code\.worktrees 下创建的临时仓库与 worktree
#           （默认在脚本退出时自动删除这两个目录）
# Output: phase0-evidence/phase0-<timestamp>.log (not committed).
# Missing CLIs are reported and skipped; this script never installs or logs in.

set -u

KEEP=0
for arg in "$@"; do
  case "$arg" in
    --keep)
      KEEP=1
      ;;
    -h|--help)
      printf 'Usage: bash scripts/phase0_smoke.sh [--keep]\n'
      printf '  --keep  保留 V6 临时仓库与 worktree（默认退出时自动删除）\n'
      exit 0
      ;;
    *)
      printf 'unknown argument: %s\n' "$arg" >&2
      exit 2
      ;;
  esac
done

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
OUT_DIR="${TLOOM_PHASE0_OUT:-$ROOT/phase0-evidence}"
mkdir -p "$OUT_DIR"
STAMP="$(date +%Y%m%d-%H%M%S)"
LOG="$OUT_DIR/phase0-$STAMP.log"
WORK="$(mktemp -d /tmp/tloom-phase0.XXXXXX)"
TIMEOUT="${TLOOM_PHASE0_TIMEOUT:-180}"
MISSING=0
FAILED=0
V6_REPO=""
V6_WT_ROOT=""

cleanup() {
  rm -rf "$WORK"
  if [ "$KEEP" -eq 0 ] && [ -n "$V6_REPO" ] && [ -n "$V6_WT_ROOT" ]; then
    rm -rf "$V6_REPO" "$V6_WT_ROOT"
  fi
}
trap cleanup EXIT

say() {
  printf '%s\n' "$*" | tee -a "$LOG"
}

section() {
  say ""
  say "===== $* ====="
}

find_cli() {
  local name="$1"
  if command -v "$name" >/dev/null 2>&1; then
    command -v "$name"
    return 0
  fi
  if command -v cmd.exe >/dev/null 2>&1; then
    local found
    found="$(cd /mnt/c 2>/dev/null && cmd.exe /c "where $name" 2>/dev/null | head -n 1 | tr -d '\r')"
    if [ -n "$found" ]; then
      wslpath -u "$found" 2>/dev/null || printf '%s\n' "$found"
      return 0
    fi
  fi
  return 1
}

run() {
  local label="$1"
  shift
  say "--- $label"
  say "\$ $*"
  if command -v timeout >/dev/null 2>&1; then
    timeout "$TIMEOUT" "$@" 2>&1 | tee -a "$LOG"
    return "${PIPESTATUS[0]}"
  fi
  "$@" 2>&1 | tee -a "$LOG"
  return "${PIPESTATUS[0]}"
}

skip() {
  MISSING=$((MISSING + 1))
  say "SKIP $1: $2"
}

must_run() {
  if ! run "$@"; then
    FAILED=$((FAILED + 1))
    say "FAILED: $1"
  fi
}

say "tloom phase 0 smoke  $(date -Is)"
say "log: $LOG"
say "workdir: $WORK"
say "note: 权限拦截、中断后重跑幂等、会话恢复等 D2 项需按下方提示人工判定并填入 implementation-gaps.md"

# --- V1 grok ---------------------------------------------------------------
section "V1 grok CLI"
GROK="$(find_cli grok || true)"
if [ -z "$GROK" ]; then
  skip "V1" "grok CLI 不在 PATH（Windows PATH 也查不到）"
else
  say "grok: $GROK"
  must_run "grok --version" "$GROK" --version
  must_run "grok --help (flags check)" bash -c "\"$GROK\" --help 2>&1 | head -n 80"
  mkdir -p "$WORK/v1"
  must_run "grok headless minimal" bash -c "cd \"$WORK/v1\" && \"$GROK\" -p 'Reply with exactly: ok' --output-format json --no-auto-update"
  say "人工核对: 输出不是 Cancelled；JSON 可解析；记录 --always-approve / --permission-mode 实际行为"
  say "D2 核对: 在临时目录用受限命令（如 rm -f probe.txt / git push）测 --deny 是否真拦住、拒绝后工作树是否干净、中断后同工作树重跑是否幂等、是否支持 --resume/session id"
fi

# --- V2 agy -----------------------------------------------------------------
section "V2 agy CLI"
AGY="$(find_cli agy || true)"
if [ -z "$AGY" ]; then
  skip "V2" "agy CLI 不在 PATH（Windows PATH 也查不到）"
else
  say "agy: $AGY"
  must_run "agy --help" "$AGY" --help
  must_run "agy -p plain smoke" bash -c "cd \"$WORK\" && \"$AGY\" -p 'Reply with ok only'"
  say "人工核对: 是否存在 --output-format；若无，adapter 走 plain 输出并按纯文本摘要处理"
  say "D2 核对: 受限动作是直接执行、报错退出还是返回待确认信号；拒绝后工作树是否干净；重跑是否幂等；是否支持会话恢复"
fi

# --- V3 codebuddy -----------------------------------------------------------
section "V3 codebuddy CLI"
CODEBUDDY="$(find_cli codebuddy || true)"
if [ -z "$CODEBUDDY" ]; then
  CODEBUDDY="$(find_cli cbc || true)"
fi
if [ -z "$CODEBUDDY" ]; then
  skip "V3" "codebuddy / cbc CLI 不在 PATH（Windows PATH 也查不到）"
else
  say "codebuddy: $CODEBUDDY"
  must_run "codebuddy --help" "$CODEBUDDY" --help
  must_run "codebuddy -p -y smoke" bash -c "cd \"$WORK\" && \"$CODEBUDDY\" -p 'echo ok' -y --output-format json"
  say "人工核对: -y 免交互范围；Windows PATH 的 node 能否驱动，必要时用 cmd.exe 包装"
  say "D2 核对: -y 下 --disallowedTools 是否真的拒绝 push/rm/装依赖；拒绝后工作树是否干净；重跑是否幂等；是否支持会话恢复"
  if command -v node >/dev/null 2>&1; then
    run "node --version" node --version || true
  else
    say "node: WSL 中不可用（adapter 走 cmd.exe 包装）"
  fi
fi

# --- V6 cross WSL/Windows ---------------------------------------------------
section "V6 cross WSL/Windows worktree"
V6_NAME="tloom-phase0-$STAMP"
V6_REPO="/mnt/c/code/$V6_NAME"
V6_WT_ROOT="/mnt/c/code/.worktrees/$V6_NAME"
V6_WT="$V6_WT_ROOT/smoke"
V6_WT_WIN="$(wslpath -w "$V6_WT" 2>/dev/null || true)"
must_run "init C:\\code test repo" bash -c "
  set -e
  mkdir -p '$V6_REPO'
  git -C '$V6_REPO' init -b main >/dev/null
  git -C '$V6_REPO' config core.filemode false
  printf 'demo\n' > '$V6_REPO/README.md'
  git -C '$V6_REPO' add README.md
  git -C '$V6_REPO' -c user.name=tloom -c user.email=tloom@local commit -m init >/dev/null
  mkdir -p '$(dirname "$V6_WT")'
  git -C '$V6_REPO' worktree add -b smoke '$V6_WT' HEAD >/dev/null
  git -C '$V6_WT' config core.filemode false
  # tloom worktree.py 会把 worktree 侧 .git 改为相对 gitdir；这里保持同等条件再验 Windows 访问
  gitdir_target=\"\$(git -C '$V6_WT' rev-parse --git-dir)\"
  rel_gitdir=\"\$(python3 -c 'import os,sys; print(os.path.relpath(sys.argv[1], sys.argv[2]).replace(os.sep, \"/\"))' \"\$gitdir_target\" '$V6_WT')\"
  printf 'gitdir: %s\\n' \"\$rel_gitdir\" > '$V6_WT/.git'
  git -C '$V6_WT' rev-parse --show-toplevel
"
must_run "git status (no filemode noise)" bash -c "git -C '$V6_WT' status --porcelain"
must_run "git diff --check (no CRLF noise)" bash -c "git -C '$V6_WT' diff --check"
if [ -n "$V6_WT_WIN" ] && command -v cmd.exe >/dev/null 2>&1; then
  must_run "cmd.exe reaches worktree" cmd.exe /c "cd /d $V6_WT_WIN && git rev-parse --show-toplevel"
else
  say "cmd.exe: 不可用，跳过 Windows 侧检查"
fi
for probe in "$GROK" "$AGY" "$CODEBUDDY"; do
  if [ -n "$probe" ] && [ -n "$V6_WT_WIN" ]; then
    run "cli from cmd.exe: $probe --version" cmd.exe /c "cd /d $V6_WT_WIN && \"$probe\" --version" || true
    break
  fi
done
if [ "$KEEP" -eq 1 ]; then
  say "V6 kept (--keep): repo=$V6_REPO worktree=$V6_WT（确认后请自行删除）"
else
  say "V6 created: repo=$V6_REPO worktree=$V6_WT（退出时自动删除；需保留请加 --keep）"
fi

section "Summary"
say "log written: $LOG"
if [ "$MISSING" -gt 0 ] || [ "$FAILED" -gt 0 ]; then
  say "missing CLIs skipped: $MISSING; failed checks: $FAILED（安装/修复后重跑本脚本）"
  exit 1
fi
say "all three CLIs found and all checks passed; review the raw output and fill evidence in docs/implementation-gaps.md"
