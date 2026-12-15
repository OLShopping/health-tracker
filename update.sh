#!/bin/bash
# ============================================================
# health-tracker NAS 一键更新脚本（zip/git 双模式部署兼容）
#
# 用法：bash update.sh
# 功能：检查 GitHub 最新版本 → 自动备份数据库 → 更新代码 →
#       重建容器 → 验证版本徽章。已是最新则直接退出。
#
# 兼容两种部署：
#   - git clone 部署（目录含 .git，工作区干净）→ git pull
#   - 其他情况 → 下载 main 分支 zip 覆盖代码（多源+校验）
# 数据目录 data/ 和 uploads/ 永不触碰。
# 国内网络：curl/git 均带镜像兜底（gh-proxy.com）。
# ============================================================
set -euo pipefail
cd "$(dirname "$0")"

REPO="https://github.com/OLShopping/health-tracker.git"
API="https://api.github.com/repos/OLShopping/health-tracker"
API_MIRROR="https://gh-proxy.com/https://api.github.com/repos/OLShopping/health-tracker"
# zip 下载源（按优先级；均已实测有效）
ZIP_SOURCES=(
  "https://gh-proxy.com/https://codeload.github.com/OLShopping/health-tracker/zip/refs/heads/main"
  "https://codeload.github.com/OLShopping/health-tracker/zip/refs/heads/main"
  "$API/zipball/main"
)
GIT_MIRROR="https://gh-proxy.com/https://github.com/"
LOG="update.log"
DB_FILE="data/health.db"

log(){ echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*" | tee -a "$LOG"; }

# fetch <输出变量> <max秒> <url1> [url2] ... —— 每源尝试 2 次（应对网络抖动）
fetch(){
  local outvar="$1"; local maxtime="$2"; shift 2
  local out="" url try
  for url in "$@"; do
    for try in 1 2; do
      if out=$(curl -sL --max-time "$maxtime" "$url" 2>/dev/null) && [ -n "$out" ]; then
        printf -v "$outvar" '%s' "$out"
        return 0
      fi
      sleep 3
    done
  done
  return 1
}

# zip 模式更新代码：逐源下载 + zip 合法性校验，data/uploads 不碰
zip_update(){
  local tmp src url ok=0
  tmp=$(mktemp -d)
  for url in "${ZIP_SOURCES[@]}"; do
    log "⬇️ 尝试下载代码包：$url"
    if curl -sL --max-time 120 "$url" -o "$tmp/repo.zip" && [ -s "$tmp/repo.zip" ]; then
      # 校验 zip 魔数（PK 开头），防止把错误页当 zip
      if [ "$(head -c 2 "$tmp/repo.zip")" = "PK" ]; then
        ok=1; break
      else
        log "⚠️ 该源返回的不是有效 zip，换源重试"
      fi
    fi
  done
  if [ $ok -ne 1 ]; then
    log "❌ 所有代码源均下载失败，代码未动"
    rm -rf "$tmp"; return 1
  fi
  if ! command -v unzip >/dev/null 2>&1; then
    apt-get update -qq >/dev/null 2>&1 && apt-get install -y -qq unzip >/dev/null 2>&1
  fi
  unzip -qo "$tmp/repo.zip" -d "$tmp/x"
  src=$(echo "$tmp"/x/*/)
  # 只覆盖代码文件，data/ uploads/ .env 等一律不碰
  cp -rf "$src/app/" "app/"
  cp "$src/docker-compose.yml" "$src/Dockerfile" "$src/requirements.txt" \
     "$src/README.md" "$src/NAS部署指南.md" "$src/update.sh" ./
  rm -rf "$tmp"
  log "✅ 代码文件已覆盖（data/uploads 未动）"
}

# ── 1. 版本检查 ────────────────────────────────────────
log "━━━ 开始检查更新 ━━━"
latest=""
if [ -d .git ] && git diff --quiet 2>/dev/null && git diff --cached --quiet 2>/dev/null; then
  # git clone 部署且工作区干净：ls-remote 查最新 tag（直连→镜像）
  latest=$(git ls-remote --tags "$REPO" 2>/dev/null \
    | grep -o 'refs/tags/v[0-9.]*' | sed 's|refs/tags/||' | sort -V | tail -1 || true)
  if [ -z "$latest" ]; then
    latest=$(git -c "url.${GIT_MIRROR}.insteadOf=https://github.com/" ls-remote --tags "$REPO" 2>/dev/null \
      | grep -o 'refs/tags/v[0-9.]*' | sed 's|refs/tags/||' | sort -V | tail -1 || true)
  fi
fi
# git 不可用或失败：GitHub API 查最新 tag（镜像优先，直连兜底）
if [ -z "$latest" ]; then
  tags_json=""
  fetch tags_json 25 "$API_MIRROR/tags" "$API/tags" || true
  latest=$(echo "$tags_json" | grep -o '"name":[[:space:]]*"v[0-9.]*"' | head -1 \
    | grep -o 'v[0-9.]*' | sed 's/^v//' || true)
fi

if [ -z "$latest" ]; then
  log "❌ 无法获取远端版本（GitHub 及镜像均不可达？），本次不执行任何操作"
  exit 1
fi
log "远端最新版本：$latest"

local=$(grep -o '<meta name="version" content="[0-9.]*"' app/templates/index.html 2>/dev/null \
  | grep -o '[0-9.]*' | head -1 || true)
log "本地页面版本：${local:-未知}"
if [ "$latest" = "$local" ]; then
  log "✅ 已是最新版本（$latest），无需更新"
  exit 0
fi

# ── 2. 备份数据库 ──────────────────────────────────────
if [ -f "$DB_FILE" ]; then
  bak="data/health.db.bak.$(date +%Y%m%d_%H%M%S)"
  cp "$DB_FILE" "$bak"
  log "🗂 数据库已备份：$bak"
else
  log "⚠️ 未找到 $DB_FILE，跳过备份"
fi

# ── 3. 更新代码 ────────────────────────────────────────
log "⬇️ 更新代码：${local:-未知} → $latest"
if [ -d .git ] && git diff --quiet 2>/dev/null && git diff --cached --quiet 2>/dev/null; then
  # 工作区干净才走 git pull，避免本地改动冲突
  if git pull --quiet || git -c "url.${GIT_MIRROR}.insteadOf=https://github.com/" pull --quiet; then
    log "✅ git pull 完成"
  else
    log "⚠️ git pull 失败（直连+镜像均不可达），回退 zip 下载模式"
    zip_update
  fi
else
  log "ℹ️ 检测到本地有改动（或非 git 部署），跳过 git，直接 zip 模式"
  zip_update
fi

# ── 4. 重建容器 ───────────────────────────────────────
log "🐳 重建容器（docker compose up -d --build）"
if ! docker compose up -d --build; then
  log "❌ 构建失败！旧容器仍在运行（数据未动），请排查后重试"
  exit 1
fi

# ── 5. 验证 ────────────────────────────────────────────
sleep 8
if curl -sf --max-time 10 "http://localhost:5555/api/health" >/dev/null 2>&1; then
  log "✅ 服务健康检查通过"
else
  log "⚠️ 健康检查未通过，请手动查看：docker compose ps / docker compose logs"
fi

page_ver=$(curl -s --max-time 10 "http://localhost:5555/" 2>/dev/null \
  | grep -o '<meta name="version" content="[0-9.]*"' | grep -o '[0-9.]*' | head -1 || true)
if [ "$page_ver" = "$latest" ]; then
  log "🎉 更新完成：页面版本徽章 v$page_ver，与远端一致"
else
  log "⚠️ 页面版本徽章为 v${page_ver:-未知}，与远端 $latest 不一致，请检查"
fi
log "━━━ 更新结束 ━━━"
