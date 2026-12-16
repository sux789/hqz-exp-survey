#!/usr/bin/env bash
# 部署到 gateway（与 hqz-survey / cam / supervision 同一套 appspec 模型）
# - 代码同步：只推运行必需文件，数据目录（instance/）不覆盖
# - appspec 落到 gateway/apps_root：新应用接入 = 一份 appspec，不改 gateway 代码
# - 首页 apps 表登记（幂等）
# - 重启 gateway 会影响所有 app（与同族部署同风险等级）
#
# 首次部署需在服务器安装依赖：
#   INSTALL=1 bash deploy.sh
set -euo pipefail

REMOTE=${REMOTE:-www@forest.bibook.top}
DEST=${DEST:-/home/www/bibook_deploy/apps/exp-survey}
APPSPEC=${APPSPEC:-./deploy/exp-survey.appspec}
GATEWAY=${GATEWAY:-/home/www/bibook_deploy/apps/gateway}
DB=${DB:-/home/www/bibook_deploy/apps/forest-data/web/forest_web.db}
# v1.8 起启用 WAL：备份必须走 sqlite3 .backup（会合并 -wal），直接 cp 主文件会漏数据
SURVEY_DB=${SURVEY_DB:-/home/www/bibook_deploy/apps/exp-survey/instance/survey.sqlite3}
KEEP_BACKUPS=${KEEP_BACKUPS:-10}

if [ ! -f "$APPSPEC" ]; then
  echo "缺少 appspec：$APPSPEC" >&2
  exit 2
fi

# 线上跑的是工作区里的文件：没提交就推上去，等于线上有一份 git 里找不到的代码，
# 出事时无法回滚到确定版本。要强行发就 ALLOW_DIRTY=1。
DEPLOY_PATHS="app.py auth.py audit.py workbook.py param_parser.py calculations.py export_xlsx.py main.py requirements.txt templates static"
if [ "${ALLOW_DIRTY:-0}" != "1" ] && git rev-parse --is-inside-work-tree >/dev/null 2>&1; then
  dirty=$(git status --porcelain -- $DEPLOY_PATHS)
  if [ -n "$dirty" ]; then
    echo "以下部署文件有未提交的改动，部署中止：" >&2
    echo "$dirty" >&2
    echo "  先提交，或确认无误后 ALLOW_DIRTY=1 bash deploy.sh" >&2
    exit 5
  fi
fi

echo "0/5 预检 forest-data 凭证（统一账号靠它，缺一个全员登录失效）"
if ! ssh "$REMOTE" "test -r /home/www/bibook_deploy/apps/forest-data/web/.secret_key && test -r '$DB'"; then
  echo "预检失败：gateway 进程读不到 forest-data 的 .secret_key 或 forest_web.db" >&2
  echo "  期望：/home/www/bibook_deploy/apps/forest-data/web/{.secret_key,forest_web.db} 对 www 可读" >&2
  exit 3
fi

echo "1/6 备份线上数据库与照片（WAL 下必须用 sqlite3 .backup）"
backup_log=$(ssh "$REMOTE" "
  set -e
  DB='${SURVEY_DB}'
  DIR=\$(dirname \"\$DB\")
  mkdir -p \"\$DIR/backups\"
  if [ -f \"\$DB\" ]; then
    TS=\$(date +%Y%m%d_%H%M%S)
    OUT=\"\$DIR/backups/deploy_\${TS}.sqlite3\"
    sqlite3 \"\$DB\" \".backup '\$OUT'\"
    sqlite3 \"\$OUT\" 'PRAGMA integrity_check;' | grep -qx ok || { echo '  备份完整性校验失败，部署中止' >&2; exit 4; }
    ls -1t \"\$DIR/backups\"/*.sqlite3 2>/dev/null | tail -n +$((KEEP_BACKUPS + 1)) | xargs -r rm -f || true
    echo \"  已备份并校验 → \$OUT\"
  else
    echo '  首次部署，无库可备份'
  fi
  # 照片与上传的原始表格不在库里：库里只存文件名，丢了就找不回来
  ARGS=''
  if [ -d \"\$DIR/photos\" ]; then ARGS=\"\$ARGS photos\"; fi
  if [ -d \"\$DIR/uploads\" ]; then ARGS=\"\$ARGS uploads\"; fi
  if [ -n \"\$ARGS\" ]; then
    TS=\$(date +%Y%m%d_%H%M%S)
    TAR=\"\$DIR/backups/deploy_\${TS}_files.tar\"
    tar -cf \"\$TAR\" -C \"\$DIR\" \$ARGS
    ls -1t \"\$DIR/backups\"/deploy_*_files.tar 2>/dev/null | tail -n +$((KEEP_BACKUPS + 1)) | xargs -r rm -f || true
    echo \"  已打包照片与上传文件 → \$TAR\"
  fi
") || { echo "备份失败，部署中止（上方为服务器输出）" >&2; exit 4; }
echo "$backup_log"
BACKUP_DB=$(printf '%s\n' "$backup_log" | sed -n 's/.*已备份并校验 → //p' | tail -n 1)
BACKUP_FILES=$(printf '%s\n' "$backup_log" | sed -n 's/.*已打包照片与上传文件 → //p' | tail -n 1)

echo "2/6 建目录并同步代码 → ${REMOTE}:${DEST}"
ssh "$REMOTE" "mkdir -p '$DEST/instance' '$GATEWAY/apps_root'"
# 注意：--exclude 用 '/' 锚定，避免误伤同名子目录（supervision 踩坑固化）
rsync -avz --exclude '__pycache__/' --exclude '*.pyc' --exclude '.DS_Store' \
  ./app.py ./auth.py ./audit.py ./workbook.py ./param_parser.py ./calculations.py ./export_xlsx.py \
  ./main.py ./requirements.txt \
  "$REMOTE:$DEST/"
rsync -avz --exclude '__pycache__/' --exclude '.DS_Store' ./templates/ "$REMOTE:$DEST/templates/"
rsync -avz --exclude '__pycache__/' --exclude '.DS_Store' ./static/ "$REMOTE:$DEST/static/"

echo "3/6 同步 appspec → ${GATEWAY}/apps_root/exp-survey.appspec"
scp -q "$APPSPEC" "$REMOTE:$GATEWAY/apps_root/exp-survey.appspec"

echo "4/6 首页 apps 表登记（幂等）"
ssh "$REMOTE" "sqlite3 '$DB' \"INSERT OR IGNORE INTO apps(code,name,description,base_path,is_active,created_at) \
  VALUES('exp-survey','抚育调查','中幼林抚育样地调查','/exp-survey',1,datetime('now','localtime'))\""

if [ "${INSTALL:-0}" = "1" ]; then
  echo "5/6 安装 Python 依赖"
  ssh "$REMOTE" "cd '$DEST' && python3 -m pip install --user -r requirements.txt"
else
  echo "5/6 跳过依赖安装（首次部署请加 INSTALL=1）"
fi

echo "6/6 优雅重载 gateway 并验证"
# 用 HUP 让 gunicorn 重载 worker：restart 会中断所有同网关 app（既有踩坑记录）
ssh "$REMOTE" "pid=\$(systemctl --user show -p MainPID --value gateway.service); \
  if [ -n \"\$pid\" ] && [ \"\$pid\" != 0 ]; then kill -HUP \"\$pid\"; else systemctl --user restart gateway.service; fi"
sleep 3
BASE_URL=${BASE_URL:-https://forest.bibook.top/exp-survey}
code=$(curl -s -o /dev/null -w "%{http_code}" "$BASE_URL/")
loc=$(curl -s -o /dev/null -w "%{redirect_url}" "$BASE_URL/")
echo "deploy: 已同步；GET /exp-survey/ → $code ${loc:+→ $loc}"
failed=0
case "$loc" in
  *forest/login*) echo "  ✓ 登录跳转正常（统一账号）" ;;
  *) echo "  ✗ 未跳到 /forest/login，检查 secret_key / FOREST_DB" >&2; failed=1 ;;
esac
# 离线版依赖这些脚本：少一个，登录页与离线录入就整体不可用（静默 404 最难查）；
# /sw.js 决定浏览器断网能不能打开页面，同样必须 200
for path in /api/me /sw.js /static/repo.js /static/offline_core.js /static/offline_store.js /static/app.js /static/style.css; do
  code=$(curl -s -o /dev/null -w "%{http_code}" "$BASE_URL$path")
  if [ "$code" = "200" ]; then
    echo "  ✓ $path → 200"
  else
    echo "  ✗ $path → $code" >&2
    failed=1
  fi
done
echo "  备份：${BACKUP_DB:-无（首次部署）}${BACKUP_FILES:+ · $BACKUP_FILES}"
if [ "$failed" != "0" ]; then
  echo "部署后校验未通过：代码已同步但服务不可信，请先排查再重试；回滚可用上面的备份。" >&2
  exit 1
fi
echo "部署完成并通过校验"
