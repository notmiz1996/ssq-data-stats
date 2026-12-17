#!/usr/bin/env bash
#
# deploy/setup_ssq.sailtoeasy.cn.sh
# 为 ssq.sailtoeasy.cn 一键配置 Gunicorn/systemd + Nginx HTTPS，并处理旧配置/旧 runserver。
#
# 用法（在项目根目录）：
#   sudo bash deploy/setup_ssq.sailtoeasy.cn.sh --dry-run   # 只打印步骤，不改任何东西，不需要 root
#   sudo bash deploy/setup_ssq.sailtoeasy.cn.sh             # 实际执行，可重复运行
#   sudo SSL_CERT=/绝对路径/fullchain.pem SSL_KEY=/绝对路径/privkey.pem \
#        bash deploy/setup_ssq.sailtoeasy.cn.sh            # 证书不在默认位置时
#
# 目标环境（按当前服务器实际值，写死在下面的常量里）：
#   Ubuntu，项目 /home/ubuntu/codes/ssq-data-stats，运行用户/组 ubuntu，
#   域名 ssq.sailtoeasy.cn，Nginx 已安装。证书选择优先级：
#     SSL_CERT/SSL_KEY 显式覆盖 > 实际证书目录（优先）
#     > /etc/letsencrypt/live/ssq.sailtoeasy.cn/（Let's Encrypt 回退）。
#   实际证书目录（负责人提供）：/etc/nginx/conf.d/ssq.sailtoeasy.cn_nginx/
#     ssq.sailtoeasy.cn_bundle.crt + ssq.sailtoeasy.cn.key。
#   服务器 nginx.conf 的 http 中先 include /etc/nginx/conf.d/*.conf，再 include
#   /etc/nginx/sites-enabled/*；conf.d 目前只有证书子目录（无 .conf），脚本只检测/备份
#   server_name 精确含本域名的启用配置，不会把证书目录当配置或误删。
#
# 安全与边界：
#   - 只操作 ssq.sailtoeasy.cn 相关配置；不删除无关 Nginx 站点。
#   - 旧 Nginx 配置先完整备份到 /root/ssq-nginx-backup-<时间>/，nginx -t 失败自动回滚。
#   - 证书先校验文件存在、可读，并用 openssl 验证证书与私钥匹配；不匹配则中止。
#   - 私钥及其稳定符号链接目标权限收紧为 600。
#   - /etc/ssq/ssq.env 先备份；保留已有 DJANGO_SECRET_KEY 与其它自定义键；权限 600 root:root；
#     不打印密钥，不创建 admin 密码。
#   - 仅停止确认属于本项目（cwd 或命令行指向项目）的 manage.py runserver；无法确认就中止。
#   - 不修改/删除 db.sqlite3（migrate 保留数据）；不执行真实部署以外的远端操作。
#   - 脚本末尾有 main 调用守卫：被 source 时只加载函数，便于本地测试 env 合并逻辑。
#
# 可覆盖的环境变量：SSL_CERT、SSL_KEY、PYTHON_BIN（默认 python3）。

set -euo pipefail

DOMAIN="ssq.sailtoeasy.cn"
PROJECT_DIR="/home/ubuntu/codes/ssq-data-stats"
APP_USER="ubuntu"
APP_GROUP="ubuntu"
APP_HOME="/home/ubuntu"
VENV_DIR="$PROJECT_DIR/.venv"
WEB_USER="www-data"
ENV_DIR="/etc/ssq"
ENV_FILE="$ENV_DIR/ssq.env"
SERVICE_NAME="ssq"
SERVICE_FILE="/etc/systemd/system/${SERVICE_NAME}.service"
NGINX_SITE_NAME="$DOMAIN"
NGINX_AVAILABLE="/etc/nginx/sites-available/$NGINX_SITE_NAME"
NGINX_ENABLED="/etc/nginx/sites-enabled/$NGINX_SITE_NAME"
SSL_DIR="/etc/nginx/ssl/$DOMAIN"
# 证书选择优先级：显式 SSL_CERT/SSL_KEY > 实际证书路径 > Let's Encrypt 回退。
ACTUAL_SSL_CERT="/etc/nginx/conf.d/${DOMAIN}_nginx/${DOMAIN}_bundle.crt"
ACTUAL_SSL_KEY="/etc/nginx/conf.d/${DOMAIN}_nginx/${DOMAIN}.key"
LE_SSL_CERT="/etc/letsencrypt/live/$DOMAIN/fullchain.pem"
LE_SSL_KEY="/etc/letsencrypt/live/$DOMAIN/privkey.pem"
SSL_CERT_OVERRIDE="${SSL_CERT:-}"
SSL_KEY_OVERRIDE="${SSL_KEY:-}"
SSL_CERT=""
SSL_KEY=""
SSL_SOURCE=""
APP_PORT="8000"
PYTHON_BIN="${PYTHON_BIN:-python3}"
SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
NGINX_CONF_SRC="$SCRIPT_DIR/nginx-ssq.sailtoeasy.cn.conf"

NGINX_BACKUP_DIR=""
ENV_BACKUP_FILE=""
SERVICE_BACKUP_FILE=""
DRY_RUN=0

declare -a OLD_NGINX_CONFIGS=()
declare -a RUNSERVER_STOP_PIDS=()
declare -a RUNSERVER_STOP_DESC=()
declare -a RUNSERVER_AMBIGUOUS_DESC=()

info() { printf '[信息] %s\n' "$*"; }
warn() { printf '[警告] %s\n' "$*" >&2; }
die() { printf '[错误] %s\n' "$*" >&2; exit 1; }
step() { printf '\n===== %s =====\n' "$*"; }

usage() {
    cat <<'EOF'
用法：
  sudo bash deploy/setup_ssq.sailtoeasy.cn.sh [--dry-run]
  sudo bash deploy/setup_ssq.sailtoeasy.cn.sh --help

目标环境（脚本内固定）：
  域名 ssq.sailtoeasy.cn；项目 /home/ubuntu/codes/ssq-data-stats；运行用户 ubuntu。
  证书选择优先级：SSL_CERT/SSL_KEY 显式覆盖 > 实际证书目录（优先）
    /etc/nginx/conf.d/ssq.sailtoeasy.cn_nginx/
      ssq.sailtoeasy.cn_bundle.crt + ssq.sailtoeasy.cn.key
    > Let's Encrypt 回退 /etc/letsencrypt/live/ssq.sailtoeasy.cn/{fullchain,privkey}.pem。

选项：
  --dry-run   只打印将执行的步骤，不修改文件、服务或进程；不需要 root。
  --help      显示本帮助。

环境变量（证书不在默认位置时，两项必须同时提供）：
  SSL_CERT=/绝对路径/fullchain.pem
  SSL_KEY=/绝对路径/privkey.pem
  PYTHON_BIN=python3        创建 .venv 时使用的 Python 解释器。

说明：
  * 实际执行必须以 root 运行，可重复执行；已有 /etc/ssq/ssq.env 会先备份。
  * 会停止确认属于本项目的 manage.py runserver；无法确认归属时中止。
  * 会先备份旧 Nginx 配置再启用新站点；nginx -t 失败自动回滚并打印备份路径。
  * 证书存在性/可读性与证书-私钥匹配用 openssl 校验；私钥权限收紧为 600。不匹配时
    在修改 Nginx 之前中止，不会用错误证书生成可用配置。
EOF
}

parse_args() {
    while (( $# > 0 )); do
        case "$1" in
            --dry-run) DRY_RUN=1 ;;
            -h|--help) usage; exit 0 ;;
            --)
                shift
                break
                ;;
            *)
                die "未知参数：$1（使用 --help 查看用法）"
                ;;
        esac
        shift
    done
    if (( $# > 0 )); then
        die "不支持的位置参数：$*（用法见 --help）"
    fi
}

print_dry_run() {
    select_ssl_pair
    cat <<EOF
[dry-run] 仅打印步骤，不会修改任何文件、服务或进程；不需要 root。
[dry-run] 实际执行：去掉 --dry-run，并用 sudo 运行。

目标环境：
  域名：$DOMAIN
  项目：$PROJECT_DIR
  运行用户/组：$APP_USER / $APP_GROUP
  证书选择优先级：SSL_CERT/SSL_KEY 显式覆盖 > 实际证书目录 > Let's Encrypt 回退
    实际证书目录：$ACTUAL_SSL_CERT
                  $ACTUAL_SSL_KEY
    LE 回退：     $LE_SSL_CERT
                  $LE_SSL_KEY
  本次将使用（来源：$SSL_SOURCE；dry-run 不校验文件存在性）：
    $SSL_CERT
    $SSL_KEY
  稳定证书路径：$SSL_DIR/fullchain.pem
                $SSL_DIR/privkey.pem
  环境文件：$ENV_FILE
  服务单元：$SERVICE_FILE
  Nginx 站点：$NGINX_AVAILABLE
              -> $NGINX_ENABLED

将执行的步骤：
  0. 预检查：root、systemctl/nginx/curl/openssl 等命令、项目/manage.py/requirements-production.txt、
     ubuntu 与 www-data 用户、项目目录可写、Nginx sites-available/sites-enabled 存在。
  1. 检查并复用 .venv；缺失时以 ubuntu 创建；以 ubuntu 安装 requirements-production.txt
     并验证 Django 5.2.9 / segno / gunicorn 可运行。
  2. 若 $ENV_FILE 已存在，先备份到 $ENV_FILE.bak-<时间>；然后合并：
     保留已有 DJANGO_SECRET_KEY 与其它自定义键/注释；确保
     DJANGO_DEBUG=0、DJANGO_ALLOWED_HOSTS=$DOMAIN、LOGIN_BASE_URL=https://$DOMAIN、
     DJANGO_TRUST_PROXY_SSL=1；缺失/为空的 DJANGO_SECRET_KEY 自动生成（不显示）；
     最后设置 600 root:root 并校验。
  3. 校验所选证书/私钥存在且可读（缺失则中止并打印实际目录/LE 的 ls 与 certbot 检查命令）；
     用 openssl 验证证书与私钥公钥匹配，不匹配则中止；把私钥（含符号链接目标）权限收紧为 600；
     创建 $SSL_DIR/ 且把 fullchain.pem、privkey.pem 链接到所选证书；创建 /var/www/certbot。
  4. 扫描 /proc 中 manage.py runserver：cwd 或命令行指向本项目则停止（SIGTERM 后必要时 SIGKILL）；
     无法确认归属则中止并提示手动停止；结束后检查 8080 是否仍有监听并警告。
  5. 若 $SERVICE_FILE 已存在，先备份到 /root/ssq-systemd-backup-<时间>/ssq.service；
     写入新单元（User/Group=ubuntu、WorkingDirectory、EnvironmentFile、
     Gunicorn 127.0.0.1:$APP_PORT、2 workers、timeout 60、--access-logfile /dev/null、
     Restart=on-failure）；执行 systemctl daemon-reload。
  6. 以 ubuntu 执行 manage.py migrate --noinput、collectstatic --noinput、check；
     查询是否已有 superuser，没有则只打印 createsuperuser 命令（不代设密码）。
  7. 检查 www-data 能否遍历 /home、/home/ubuntu、/home/ubuntu/codes、项目目录；
     仅必要时 chmod o+x；检查 staticfiles 权限，仅必要时 chmod -R o+rX；打印每处修改；
     仍不满足则中止说明。
  8. 查找 sites-enabled（全量 include）/conf.d（仅 *.conf）中 server_name 精确包含 $DOMAIN
     的旧配置；
     连同将被替换的目标文件/符号链接及链接目标，完整备份到 /root/ssq-nginx-backup-<时间>/；
     禁用旧配置，安装 $NGINX_AVAILABLE 并链接到 $NGINX_ENABLED；执行 nginx -t；
     失败则删除新站点、恢复备份、打印恢复路径并中止；成功后保留备份。
     （conf.d 中的证书子目录不是 .conf，不会被当作 Nginx 站点备份/删除。）
  9. systemctl enable ssq 并 restart，等待 active；systemctl enable nginx 并 reload（未运行则 start）。
  10. curl 本地回环验收：HTTP 301 到 https://$DOMAIN/、HTTPS 首页 302 到 /login/、
      /login/ 与 /admin/login/ 及 /static/admin/css/base.css 返回 200。
  11. 输出访问地址、admin 地址、生成登录链接提示、备份位置与常用重启/日志命令。

注意：
  * 真正执行时不打印任何密钥；/etc/ssq/ssq.env 权限固定 600 root:root。
  * 不会用 root 去放宽 /home 或项目目录的读取权限；只做最小 o+x / staticfiles o+rX。
  * 若证书或现有配置与本脚本假设不符，脚本会在动 Nginx 之前中止。
  * 默认实际证书目录是负责人提供的 /etc/nginx/conf.d/${DOMAIN}_nginx/；找不到完整的一对时
    才回退 Let's Encrypt；也可同时用 SSL_CERT/SSL_KEY 显式覆盖。
EOF
}

require_root() {
    if [[ "$(id -u)" -ne 0 ]]; then
        die "需要 root 权限，请使用：sudo bash $0"
    fi
}

# 以 ubuntu 身份在项目目录执行命令，并设置合理的 HOME（避免 pip 写到 /root）。
run_as_app() {
    if command -v runuser >/dev/null 2>&1; then
        runuser -u "$APP_USER" -- env HOME="$APP_HOME" USER="$APP_USER" LOGNAME="$APP_USER" \
            bash -c 'cd "$1" || exit 1; shift; exec "$@"' _ "$PROJECT_DIR" "$@"
    else
        sudo -u "$APP_USER" -H bash -c 'cd "$1" || exit 1; shift; exec "$@"' _ "$PROJECT_DIR" "$@"
    fi
}

# 以 www-data 身份执行只读检查。
run_as_web_user() {
    if command -v runuser >/dev/null 2>&1; then
        runuser -u "$WEB_USER" -- "$@"
    else
        sudo -u "$WEB_USER" -- "$@"
    fi
}

preflight() {
    local cmd
    for cmd in systemctl nginx curl openssl install stat awk grep find date ln readlink; do
        command -v "$cmd" >/dev/null 2>&1 \
            || die "缺少命令 $cmd。请先安装（例如：sudo apt-get install -y nginx curl）后重试。"
    done
    if ! command -v runuser >/dev/null 2>&1 && ! command -v sudo >/dev/null 2>&1; then
        die "缺少 runuser/sudo，无法以 $APP_USER 或 $WEB_USER 身份执行命令。"
    fi
    if ! command -v "$PYTHON_BIN" >/dev/null 2>&1 && ! command -v openssl >/dev/null 2>&1; then
        die "缺少 $PYTHON_BIN/openssl，无法创建虚拟环境或生成 DJANGO_SECRET_KEY。"
    fi
    if command -v "$PYTHON_BIN" >/dev/null 2>&1; then
        PYTHON_BIN="$(command -v "$PYTHON_BIN")"
    fi
    id -u "$APP_USER" >/dev/null 2>&1 || die "系统用户不存在：$APP_USER"
    getent group "$APP_GROUP" >/dev/null 2>&1 || die "系统组不存在：$APP_GROUP"
    id -u "$WEB_USER" >/dev/null 2>&1 || die "系统用户不存在：$WEB_USER（Nginx 可能未安装）"
    local actual_home
    actual_home="$(getent passwd "$APP_USER" | cut -d: -f6 || true)"
    [[ "$actual_home" == "$APP_HOME" ]] \
        || die "$APP_USER 的主目录是 ${actual_home:-未知}，与脚本假设的 $APP_HOME 不一致，请先核对环境。"
    [[ -d "$PROJECT_DIR" ]] || die "项目目录不存在：$PROJECT_DIR"
    [[ -f "$PROJECT_DIR/manage.py" ]] || die "找不到 $PROJECT_DIR/manage.py，请确认项目路径。"
    [[ -f "$PROJECT_DIR/requirements-production.txt" ]] \
        || die "找不到 $PROJECT_DIR/requirements-production.txt。"
    [[ -f "$NGINX_CONF_SRC" ]] || die "找不到 Nginx 配置源文件：$NGINX_CONF_SRC"
    [[ -d /etc/nginx/sites-available && -d /etc/nginx/sites-enabled ]] \
        || die "Nginx 配置目录不存在，请确认 Nginx 已安装（sudo apt-get install -y nginx）。"
    if [[ -L "$ENV_FILE" ]]; then
        die "环境文件 $ENV_FILE 是符号链接；为安全起见，请先备份并改为普通文件后再运行本脚本。"
    fi
    if [[ -d /etc/nginx/conf.d ]]; then :; else warn "目录 /etc/nginx/conf.d 不存在，将跳过该处旧配置检测。"; fi
    if [[ -d "$SSL_DIR/fullchain.pem" || -d "$SSL_DIR/privkey.pem" ]]; then
        die "稳定证书路径 $SSL_DIR 下存在同名目录，请人工处理后再运行。"
    fi
    run_as_app test -w "$PROJECT_DIR" \
        || die "$APP_USER 对项目目录 $PROJECT_DIR 没有写权限，请先修正属主/权限（不要用 root 强行运行应用）。"
    if [[ -e "$PROJECT_DIR/db.sqlite3" ]]; then
        run_as_app test -w "$PROJECT_DIR/db.sqlite3" \
            || die "$APP_USER 对 $PROJECT_DIR/db.sqlite3 没有写权限，migrate 可能失败，请先修正属主/权限。"
    fi
    info "预检查通过：$APP_USER、$WEB_USER、Nginx 目录、项目文件均存在。"
}

ensure_venv_and_requirements() {
    if [[ -d "$VENV_DIR" ]]; then
        [[ -x "$VENV_DIR/bin/python" ]] \
            || die "现有 $VENV_DIR 不完整（缺少可执行的 bin/python）。请备份后删除重建，或修复虚拟环境。"
        run_as_app test -w "$VENV_DIR" \
            || die "$APP_USER 对 $VENV_DIR 没有写权限，无法安装依赖；请先修正属主（建议 ubuntu:ubuntu）。"
        info "复用现有虚拟环境：$VENV_DIR"
    elif [[ -e "$VENV_DIR" ]]; then
        die "$VENV_DIR 不是目录，请人工检查。"
    else
        run_as_app test -w "$PROJECT_DIR" \
            || die "$APP_USER 对 $PROJECT_DIR 没有写权限，无法创建 .venv。"
        info "未找到 .venv，正在以 $APP_USER 创建（$PYTHON_BIN -m venv）..."
        if ! run_as_app "$PYTHON_BIN" -m venv "$VENV_DIR"; then
            die "创建 .venv 失败。若缺少 venv 模块，请先执行：sudo apt-get install -y python3-venv"
        fi
    fi
    [[ -x "$VENV_DIR/bin/python" ]] || die "虚拟环境仍缺少可执行的 $VENV_DIR/bin/python。"
    local py_version
    py_version="$(run_as_app "$VENV_DIR/bin/python" --version 2>&1 | head -n 1 || true)"
    info "虚拟环境解释器：${py_version:-未知}"
    info "正在安装/更新生产依赖 requirements-production.txt（含固定版本 Gunicorn）..."
    if ! run_as_app "$VENV_DIR/bin/python" -m pip install -r "$PROJECT_DIR/requirements-production.txt"; then
        die "安装依赖失败。请检查服务器出站网络/PyPI 可达性后重试。"
    fi
    [[ -x "$VENV_DIR/bin/gunicorn" ]] \
        || die "依赖安装后仍找不到 $VENV_DIR/bin/gunicorn，请检查 requirements-production.txt。"
    local versions
    versions="$(run_as_app "$VENV_DIR/bin/python" -c \
        'import sys, django, segno; print("Python %s / Django %s / segno %s" % (sys.version.split()[0], django.get_version(), segno.__version__))' \
        2>&1 || true)"
    info "${versions:-已安装 Django/segno，但版本查询失败，请人工确认。}"
    run_as_app "$VENV_DIR/bin/gunicorn" --version >/dev/null 2>&1 \
        || die "$VENV_DIR/bin/gunicorn 无法运行，请检查虚拟环境（是否 Linux 环境的 .venv）。"
}

normalize_env_value() {
    local value=$1
    local first last
    value="${value%$'\r'}"
    if (( ${#value} >= 2 )); then
        first="${value:0:1}"
        last="${value: -1}"
        if [[ ( "$first" == '"' && "$last" == '"' ) || ( "$first" == "'" && "$last" == "'" ) ]]; then
            value="${value:1:${#value}-2}"
        fi
    fi
    printf '%s' "$value"
}

generate_secret_key() {
    local secret=""
    if command -v "$PYTHON_BIN" >/dev/null 2>&1; then
        secret="$("$PYTHON_BIN" -c 'import secrets; print(secrets.token_hex(32))' 2>/dev/null || true)"
    fi
    if [[ -z "$secret" ]] && command -v openssl >/dev/null 2>&1; then
        secret="$(openssl rand -hex 32 2>/dev/null || true)"
    fi
    printf '%s' "$secret"
}

env_desired_value() {
    case "$1" in
        DJANGO_DEBUG) printf '0' ;;
        DJANGO_ALLOWED_HOSTS) printf '%s' "$DOMAIN" ;;
        LOGIN_BASE_URL) printf 'https://%s' "$DOMAIN" ;;
        DJANGO_TRUST_PROXY_SSL) printf '1' ;;
    esac
}

# 纯文本合并 helper：可被 source 后单独测试。
# 保留已有 DJANGO_SECRET_KEY（非空时）、其它自定义键与注释；确保 4 个必需键；
# 缺失/为空的 DJANGO_SECRET_KEY 自动生成（不打印）。只写文件，不改属主（由调用方 chown）。
merge_env_file() {
    local file=$1
    local dir tmp line key value norm desired
    local old_secret_line="" old_secret_norm="" secret_to_write="" secret_written=0
    local changed=0
    local -A seen=()
    dir="$(dirname -- "$file")"
    [[ -d "$dir" ]] || die "环境文件目录不存在：$dir"
    tmp="$(mktemp "${file}.tmp.XXXXXX")"

    # 先查找已有的非空 SECRET_KEY 行（只读，不 source 文件）。
    if [[ -f "$file" ]]; then
        while IFS= read -r line || [[ -n "$line" ]]; do
            if [[ "$line" =~ ^[[:space:]]*(export[[:space:]]+)?DJANGO_SECRET_KEY[[:space:]]*=[[:space:]]*(.*)$ ]]; then
                value="${BASH_REMATCH[2]}"
                norm="$(normalize_env_value "$value")"
                if [[ -n "$norm" && -z "$old_secret_line" ]]; then
                    old_secret_line="$line"
                    old_secret_norm="$norm"
                fi
            fi
        done < "$file"
    fi
    if [[ -z "$old_secret_line" ]]; then
        secret_to_write="$(generate_secret_key)"
        if [[ -z "$secret_to_write" ]]; then
            rm -f -- "$tmp"
            die "无法生成 DJANGO_SECRET_KEY（需要 $PYTHON_BIN 或 openssl）。"
        fi
        warn "未发现有效的 DJANGO_SECRET_KEY，将生成新的强随机密钥（不显示内容）。"
    fi

    if [[ ! -f "$file" ]]; then
        {
            printf '%s\n' "# /etc/ssq/ssq.env —— 由 deploy/setup_ssq.sailtoeasy.cn.sh 创建/维护。"
            printf '%s\n' "# 权限必须保持 600 root:root；不要提交到 Git 或发送给他人。修改后执行：sudo systemctl restart ssq"
            printf '\n'
            printf 'DJANGO_DEBUG=%s\n' "$(env_desired_value DJANGO_DEBUG)"
            printf 'DJANGO_SECRET_KEY=%s\n' "$secret_to_write"
            printf 'DJANGO_ALLOWED_HOSTS=%s\n' "$(env_desired_value DJANGO_ALLOWED_HOSTS)"
            printf 'LOGIN_BASE_URL=%s\n' "$(env_desired_value LOGIN_BASE_URL)"
            printf 'DJANGO_TRUST_PROXY_SSL=%s\n' "$(env_desired_value DJANGO_TRUST_PROXY_SSL)"
        } > "$tmp"
        info "已创建环境文件 $file"
    else
        : > "$tmp"
        while IFS= read -r line || [[ -n "$line" ]]; do
            if [[ "$line" =~ ^[[:space:]]*(export[[:space:]]+)?(DJANGO_DEBUG|DJANGO_ALLOWED_HOSTS|LOGIN_BASE_URL|DJANGO_TRUST_PROXY_SSL)[[:space:]]*=[[:space:]]*(.*)$ ]]; then
                key="${BASH_REMATCH[2]}"
                value="${BASH_REMATCH[3]}"
                if [[ -n "${seen[$key]:-}" ]]; then
                    warn "删除重复的 $key 配置行"
                    continue
                fi
                seen[$key]=1
                norm="$(normalize_env_value "$value")"
                desired="$(env_desired_value "$key")"
                printf '%s=%s\n' "$key" "$desired" >> "$tmp"
                if [[ "$norm" != "$desired" ]]; then
                    info "  更新 $key（旧值不同）→ $desired"
                    changed=$((changed + 1))
                fi
                continue
            fi
            if [[ "$line" =~ ^[[:space:]]*(export[[:space:]]+)?DJANGO_SECRET_KEY[[:space:]]*=[[:space:]]*(.*)$ ]]; then
                value="${BASH_REMATCH[2]}"
                value="${value%$'\r'}"
                norm="$(normalize_env_value "$value")"
                if [[ -n "$old_secret_line" ]]; then
                    if (( secret_written == 0 )) && [[ -n "$norm" && "$norm" == "$old_secret_norm" ]]; then
                        printf 'DJANGO_SECRET_KEY=%s\n' "$value" >> "$tmp"
                        secret_written=1
                    else
                        warn "删除重复/为空的 DJANGO_SECRET_KEY 行"
                    fi
                elif (( secret_written == 0 )); then
                    printf 'DJANGO_SECRET_KEY=%s\n' "$secret_to_write" >> "$tmp"
                    secret_written=1
                else
                    warn "删除重复的 DJANGO_SECRET_KEY 行"
                fi
                continue
            fi
            printf '%s\n' "$line" >> "$tmp"
        done < "$file"

        for key in DJANGO_DEBUG DJANGO_ALLOWED_HOSTS LOGIN_BASE_URL DJANGO_TRUST_PROXY_SSL; do
            if [[ -z "${seen[$key]:-}" ]]; then
                printf '%s=%s\n' "$key" "$(env_desired_value "$key")" >> "$tmp"
                info "  补写 $key=$(env_desired_value "$key")"
                changed=$((changed + 1))
            fi
        done
        if (( secret_written == 0 )); then
            if [[ -n "$old_secret_line" ]]; then
                # 理论上不会走到：上面循环已写过第一条非空 secret；这里兜底。
                printf 'DJANGO_SECRET_KEY=%s\n' "$old_secret_line" >> "$tmp"
            else
                printf 'DJANGO_SECRET_KEY=%s\n' "$secret_to_write" >> "$tmp"
            fi
        fi
        if (( changed == 0 )); then
            info "环境文件已包含所需配置；其它自定义键与注释保持不变。"
        else
            info "环境文件已更新 $changed 个配置项；其它自定义键与注释保持不变。"
        fi
    fi

    chmod 600 -- "$tmp"
    mv -f -- "$tmp" "$file"
}

prepare_env_file() {
    local base bak n mode
    if [[ ! -d "$ENV_DIR" ]]; then
        install -d -m 750 -o root -g root -- "$ENV_DIR"
    fi
    if [[ -f "$ENV_FILE" ]]; then
        base="${ENV_FILE}.bak-$(date +%Y%m%d-%H%M%S)"
        bak="$base"
        n=1
        while [[ -e "$bak" ]]; do
            bak="${base}-${n}"
            n=$((n + 1))
        done
        cp -a -- "$ENV_FILE" "$bak"
        chown root:root -- "$bak"
        chmod 600 -- "$bak"
        ENV_BACKUP_FILE="$bak"
        info "已备份现有环境文件：$bak"
    fi
    merge_env_file "$ENV_FILE"
    chown root:root -- "$ENV_FILE"
    chmod 600 -- "$ENV_FILE"
    mode="$(stat -c '%a %U:%G' -- "$ENV_FILE")"
    [[ "$mode" == "600 root:root" ]] \
        || die "环境文件权限异常：$mode（要求 600 root:root）。"
    info "环境文件权限校验通过：$(stat -c '%a %U:%G %n' -- "$ENV_FILE")"
    info "已确保 DJANGO_DEBUG=0、DJANGO_ALLOWED_HOSTS=$DOMAIN、LOGIN_BASE_URL=https://$DOMAIN、DJANGO_TRUST_PROXY_SSL=1；密钥未打印。"
    if [[ -n "$ENV_BACKUP_FILE" ]]; then
        info "环境文件回退命令：sudo cp -a '$ENV_BACKUP_FILE' '$ENV_FILE' && sudo chown root:root '$ENV_FILE' && sudo chmod 600 '$ENV_FILE'"
    fi
}

# 证书选择顺序：环境变量显式覆盖（两项必须同时给出）> 实际证书目录 > Let's Encrypt 回退。
select_ssl_pair() {
    if [[ -n "$SSL_CERT_OVERRIDE" || -n "$SSL_KEY_OVERRIDE" ]]; then
        if [[ -z "$SSL_CERT_OVERRIDE" || -z "$SSL_KEY_OVERRIDE" ]]; then
            die "SSL_CERT 与 SSL_KEY 必须同时提供（显式覆盖不允许只给一个）。"
        fi
        SSL_CERT="$SSL_CERT_OVERRIDE"
        SSL_KEY="$SSL_KEY_OVERRIDE"
        SSL_SOURCE="环境变量 SSL_CERT/SSL_KEY 显式覆盖"
        return 0
    fi
    if [[ -f "$ACTUAL_SSL_CERT" && -f "$ACTUAL_SSL_KEY" ]]; then
        SSL_CERT="$ACTUAL_SSL_CERT"
        SSL_KEY="$ACTUAL_SSL_KEY"
        SSL_SOURCE="实际证书目录（优先）"
        return 0
    fi
    if [[ -f "$LE_SSL_CERT" && -f "$LE_SSL_KEY" ]]; then
        SSL_CERT="$LE_SSL_CERT"
        SSL_KEY="$LE_SSL_KEY"
        SSL_SOURCE="Let's Encrypt 回退"
        return 0
    fi
    # 两套都不完整：保留实际路径作为默认提示，由 prepare_ssl 校验并中止。
    SSL_CERT="$ACTUAL_SSL_CERT"
    SSL_KEY="$ACTUAL_SSL_KEY"
    SSL_SOURCE="实际证书目录（未找到完整一对，待校验）"
}

# 只读校验：证书与私钥的公钥是否一致。可被 source 后单独测试。
cert_key_match() {
    local cert=$1 key=$2 cert_pub key_pub
    cert_pub="$(openssl x509 -in "$cert" -pubkey -noout 2>/dev/null | openssl sha256 2>/dev/null | awk '{print $NF}' || true)"
    key_pub="$(openssl pkey -in "$key" -passin pass: -pubout 2>/dev/null | openssl sha256 2>/dev/null | awk '{print $NF}' || true)"
    [[ -n "$cert_pub" && -n "$key_pub" && "$cert_pub" == "$key_pub" ]]
}

ssl_check_hint() {
    warn "请先检查证书文件是否存在、可读，并确认证书与私钥匹配："
    warn "  sudo ls -l /etc/nginx/conf.d/${DOMAIN}_nginx/"
    warn "  sudo ls -l /etc/letsencrypt/live/$DOMAIN/"
    warn "  sudo certbot certificates"
    warn "  sudo ls -l '$SSL_CERT' '$SSL_KEY'"
    warn "  sudo openssl x509 -in '$SSL_CERT' -noout -subject -issuer -dates"
    warn "  sudo openssl pkey -in '$SSL_KEY' -passin pass: -pubout | openssl sha256"
    warn "如证书在其它位置，请同时用绝对路径覆盖 SSL_CERT 与 SSL_KEY："
    warn "  sudo SSL_CERT=/绝对路径/fullchain.pem SSL_KEY=/绝对路径/privkey.pem bash $0"
}

prepare_ssl() {
    local link name existing old_mode new_mode
    select_ssl_pair
    if [[ "$SSL_SOURCE" == "Let's Encrypt 回退" ]]; then
        if [[ -e "$ACTUAL_SSL_CERT" || -e "$ACTUAL_SSL_KEY" ]]; then
            warn "实际证书目录中的证书/私钥不完整，回退到 Let's Encrypt："
            warn "  $LE_SSL_CERT"
            warn "  $LE_SSL_KEY"
        fi
    fi
    info "使用证书（来源：$SSL_SOURCE）："
    info "  $SSL_CERT"
    info "  $SSL_KEY"

    if [[ "$SSL_CERT" != /* || "$SSL_KEY" != /* ]]; then
        ssl_check_hint
        die "SSL_CERT/SSL_KEY 必须是绝对路径（当前：$SSL_CERT / $SSL_KEY）。未修改任何 Nginx 配置。"
    fi
    if [[ ! -f "$SSL_CERT" ]]; then
        if [[ "$SSL_SOURCE" == "实际证书目录（未找到完整一对，待校验）" ]]; then
            warn "实际证书目录与 Let's Encrypt 回退路径都未找到完整的一对证书/私钥。"
        fi
        ssl_check_hint
        die "找不到 SSL 证书文件：$SSL_CERT。未修改任何 Nginx 配置。"
    fi
    if [[ ! -r "$SSL_CERT" ]]; then
        ssl_check_hint
        die "SSL 证书文件不可读：$SSL_CERT。未修改任何 Nginx 配置。"
    fi
    if [[ ! -f "$SSL_KEY" ]]; then
        ssl_check_hint
        die "找不到 SSL 私钥文件：$SSL_KEY。未修改任何 Nginx 配置。"
    fi
    if [[ ! -r "$SSL_KEY" ]]; then
        ssl_check_hint
        die "SSL 私钥文件不可读：$SSL_KEY。未修改任何 Nginx 配置。"
    fi

    # 用 openssl 验证证书和私钥是否为同一对（-passin 防止加密私钥交互式等待）。
    if ! cert_key_match "$SSL_CERT" "$SSL_KEY"; then
        warn "证书与私钥不匹配，或无法用 openssl 解析证书/私钥。"
        ssl_check_hint
        die "证书校验失败（私钥可能加密、格式不支持，或证书与私钥不是同一对）。未修改任何 Nginx 配置。"
    fi
    info "证书与私钥公钥匹配校验通过。"

    # 收紧实际私钥权限（chmod 默认跟随符号链接，因此对 LE live 链接也会作用于其目标）。
    old_mode="$(stat -L -c '%a' -- "$SSL_KEY" 2>/dev/null || true)"
    if ! chmod 600 -- "$SSL_KEY"; then
        die "无法将私钥权限收紧为 600：$SSL_KEY"
    fi
    new_mode="$(stat -L -c '%a' -- "$SSL_KEY" 2>/dev/null || true)"
    if [[ "$old_mode" != "$new_mode" ]]; then
        info "已将实际私钥权限收紧为 600：$SSL_KEY（${old_mode:-未知} -> ${new_mode:-未知}）"
    else
        info "实际私钥权限已为 600：$SSL_KEY"
    fi
    [[ "$new_mode" == "600" ]] || die "私钥权限仍不是 600：$SSL_KEY（当前 ${new_mode:-未知}）。"

    if [[ ! -d "$SSL_DIR" ]]; then
        install -d -m 755 -o root -g root -- "$SSL_DIR"
    fi
    install -d -m 755 -o root -g root -- /var/www/certbot

    for name in fullchain.pem privkey.pem; do
        link="$SSL_DIR/$name"
        if [[ -d "$link" ]]; then
            die "证书稳定路径是目录，无法创建符号链接：$link"
        fi
        if [[ -e "$link" && ! -L "$link" ]]; then
            existing="$link.bak-$(date +%Y%m%d-%H%M%S)"
            mv -- "$link" "$existing"
            info "已备份原有非符号链接文件：$link -> $existing"
        fi
    done
    ln -sfn -- "$SSL_CERT" "$SSL_DIR/fullchain.pem"
    ln -sfn -- "$SSL_KEY" "$SSL_DIR/privkey.pem"
    # 稳定链接的“目标”权限必须为 600；符号链接自身的权限位在 Linux 上无实际意义。
    chmod 600 -- "$SSL_DIR/privkey.pem" || die "无法收紧稳定私钥链接目标权限：$SSL_DIR/privkey.pem"

    if [[ ! -r "$SSL_DIR/fullchain.pem" || ! -r "$SSL_DIR/privkey.pem" ]]; then
        ssl_check_hint
        die "创建的证书符号链接不可读：$SSL_DIR/fullchain.pem 或 $SSL_DIR/privkey.pem"
    fi
    if [[ "$(stat -L -c '%a' -- "$SSL_DIR/privkey.pem" 2>/dev/null || true)" != "600" ]]; then
        die "稳定私钥链接目标的权限不是 600：$SSL_DIR/privkey.pem（指向 $(readlink -- "$SSL_DIR/privkey.pem")）"
    fi
    info "稳定链接：$SSL_DIR/fullchain.pem -> $(readlink -- "$SSL_DIR/fullchain.pem")"
    info "          $SSL_DIR/privkey.pem -> $(readlink -- "$SSL_DIR/privkey.pem")（目标权限 600）"
    info "已准备 ACME webroot 目录：/var/www/certbot（仅使用 Let's Encrypt 续期时相关；自有证书可忽略）"
}

# 扫描 /proc 中所有 manage.py runserver，按 cwd / 命令行区分本项目与无关进程。
# 属于本项目（cwd 在项目内，或命令行含项目路径）→ RUNSERVER_STOP_*；
# cwd 可读且确认不在项目内 → 视为无关，忽略；
# cwd 不可读且命令行也不含项目路径 → 无法确认 → RUNSERVER_AMBIGUOUS_DESC，调用方应中止。
scan_runservers() {
    RUNSERVER_STOP_PIDS=()
    RUNSERVER_STOP_DESC=()
    RUNSERVER_AMBIGUOUS_DESC=()
    local project_real d pid cmd user cwd confirmed desc
    project_real="$(readlink -f -- "$PROJECT_DIR" 2>/dev/null || printf '%s' "$PROJECT_DIR")"
    for d in /proc/[0-9]*; do
        [[ -r "$d/cmdline" ]] || continue
        cmd="$(tr '\0' ' ' < "$d/cmdline" 2>/dev/null || true)"
        [[ "$cmd" =~ manage\.py[[:space:]]+runserver ]] || continue
        pid="${d#/proc/}"
        [[ "$pid" == "$$" ]] && continue
        user="$(stat -c '%U' -- "$d" 2>/dev/null || true)"
        cwd="$(readlink -f -- "$d/cwd" 2>/dev/null || true)"
        confirmed=0
        if [[ -n "$cwd" ]]; then
            case "$cwd" in
                "$PROJECT_DIR"|"$PROJECT_DIR"/*|"$project_real"|"$project_real"/*) confirmed=1 ;;
            esac
        fi
        if [[ "$cmd" == *"$PROJECT_DIR/"* || "$cmd" == *"$project_real/"* ]]; then
            confirmed=1
        fi
        desc="PID $pid（用户 ${user:-未知}）：${cmd:0:220}；cwd=${cwd:-无法读取}"
        if (( confirmed )); then
            RUNSERVER_STOP_PIDS+=("$pid")
            RUNSERVER_STOP_DESC+=("$desc")
        elif [[ -z "$cwd" ]]; then
            RUNSERVER_AMBIGUOUS_DESC+=("$desc")
        fi
        # 其它情况：cwd 可读且不在项目内，判定为无关项目的 runserver，不处理。
    done
}

stop_old_runserver() {
    local pid alive waited listeners
    scan_runservers
    if (( ${#RUNSERVER_AMBIGUOUS_DESC[@]} > 0 )); then
        warn "发现无法确认归属的 manage.py runserver（cwd 不可读且命令行不含本项目路径）："
        printf '  - %s\n' "${RUNSERVER_AMBIGUOUS_DESC[@]}" >&2
        die "为避免误杀无关进程，脚本已中止。请手动确认并停止上述进程（例如 sudo kill <PID>）后重试。"
    fi
    if (( ${#RUNSERVER_STOP_PIDS[@]} == 0 )); then
        info "未发现本项目仍在运行的 manage.py runserver。"
    else
        info "发现属于本项目的 manage.py runserver，准备停止："
        printf '  - %s\n' "${RUNSERVER_STOP_DESC[@]}"
        for pid in "${RUNSERVER_STOP_PIDS[@]}"; do
            kill -TERM "$pid" 2>/dev/null || true
        done
        waited=0
        while (( waited < 20 )); do
            alive=()
            for pid in "${RUNSERVER_STOP_PIDS[@]}"; do
                if kill -0 "$pid" 2>/dev/null; then
                    alive+=("$pid")
                fi
            done
            if (( ${#alive[@]} == 0 )); then
                break
            fi
            sleep 0.5
            waited=$((waited + 1))
        done
        if (( ${#alive[@]} > 0 )); then
            warn "部分 runserver 未在 10 秒内退出，发送 SIGKILL：${alive[*]}"
            for pid in "${alive[@]}"; do
                kill -KILL "$pid" 2>/dev/null || true
            done
            sleep 1
        fi
        scan_runservers
        if (( ${#RUNSERVER_AMBIGUOUS_DESC[@]} > 0 )); then
            warn "停止后出现无法确认归属的 runserver："
            printf '  - %s\n' "${RUNSERVER_AMBIGUOUS_DESC[@]}" >&2
            die "请手动确认并停止上述进程后重试。"
        fi
        if (( ${#RUNSERVER_STOP_PIDS[@]} > 0 )); then
            warn "仍检测到本项目的 runserver："
            printf '  - %s\n' "${RUNSERVER_STOP_DESC[@]}" >&2
            die "旧开发服务器未能全部停止；请手动停止后重试。"
        fi
        info "已停止本项目的旧 runserver。"
    fi

    if command -v ss >/dev/null 2>&1; then
        listeners="$(ss -lntpH 'sport = :8080' 2>/dev/null || true)"
        if [[ -n "$listeners" ]]; then
            warn "端口 8080 仍有监听（可能不是本项目 runserver，脚本未动它）；请人工确认它未对公网暴露："
            printf '%s\n' "$listeners" >&2
        fi
    fi
}

install_service_unit() {
    local tmp base backup_dir n
    if [[ -f "$SERVICE_FILE" ]]; then
        base="/root/ssq-systemd-backup-$(date +%Y%m%d-%H%M%S)"
        backup_dir="$base"
        n=1
        while [[ -e "$backup_dir" ]]; do
            backup_dir="${base}-${n}"
            n=$((n + 1))
        done
        install -d -m 700 -o root -g root -- "$backup_dir"
        cp -a -- "$SERVICE_FILE" "$backup_dir/ssq.service"
        SERVICE_BACKUP_FILE="$backup_dir/ssq.service"
        info "已备份现有 systemd 单元：$SERVICE_BACKUP_FILE"
    fi
    tmp="$(mktemp)"
    cat > "$tmp" <<EOF
# /etc/systemd/system/${SERVICE_NAME}.service
# 由 deploy/setup_ssq.sailtoeasy.cn.sh 安装（目标环境：${DOMAIN}、项目 ${PROJECT_DIR}、用户 ${APP_USER}）。
# 环境变量由 root 从 ${ENV_FILE} 读取后注入进程；不要把密钥写进本单元。
[Unit]
Description=SSQ lottery statistics (Django + Gunicorn)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=${APP_USER}
Group=${APP_GROUP}
WorkingDirectory=${PROJECT_DIR}
EnvironmentFile=${ENV_FILE}
# 只监听 127.0.0.1:${APP_PORT}，公网只暴露 Nginx 的 80/443。
# --timeout 60：Gunicorn worker 超时；应用访问官网接口自身超时 15 秒。
# --access-logfile /dev/null：避免 /enter/<token>/ 路径写入 Gunicorn 访问日志。
ExecStart=${VENV_DIR}/bin/gunicorn ssq_project.wsgi:application \\
    --bind 127.0.0.1:${APP_PORT} \\
    --workers 2 \\
    --timeout 60 \\
    --graceful-timeout 30 \\
    --access-logfile /dev/null \\
    --error-logfile - \\
    --capture-output
Restart=on-failure
RestartSec=5

# 基础加固；项目在 /home 下，不能加 ProtectHome=true（会阻止读取代码）。
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=full

[Install]
WantedBy=multi-user.target
EOF
    install -m 644 -o root -g root -- "$tmp" "$SERVICE_FILE"
    rm -f -- "$tmp"
    info "已安装/更新服务单元：$SERVICE_FILE"
    info "  User=$APP_USER Group=$APP_GROUP WorkingDirectory=$PROJECT_DIR"
    info "  Gunicorn 127.0.0.1:$APP_PORT，2 workers，timeout 60，Restart=on-failure，--access-logfile /dev/null"
    systemctl daemon-reload
}

run_manage_commands() {
    info "以 $APP_USER 执行 migrate（保留现有 db.sqlite3）..."
    if ! run_as_app "$VENV_DIR/bin/python" manage.py migrate --noinput; then
        die "migrate 失败，请查看上面的输出；数据库未被脚本删除。"
    fi
    info "以 $APP_USER 执行 collectstatic..."
    if ! run_as_app "$VENV_DIR/bin/python" manage.py collectstatic --noinput; then
        die "collectstatic 失败。"
    fi
    info "以 $APP_USER 执行 manage.py check..."
    if ! run_as_app "$VENV_DIR/bin/python" manage.py check; then
        die "manage.py check 失败。"
    fi
    local super_output
    if super_output="$(run_as_app "$VENV_DIR/bin/python" manage.py shell -c \
        "from django.contrib.auth import get_user_model; print('SSQ_SUPERUSER_FOUND' if get_user_model().objects.filter(is_superuser=True).exists() else 'SSQ_SUPERUSER_MISSING')" \
        2>&1)"; then
        if [[ "$super_output" == *SSQ_SUPERUSER_FOUND* ]]; then
            info "数据库中已有超级管理员，跳过创建。"
        else
            info "未检测到超级管理员；脚本不会代设密码。请自行执行："
            printf '  sudo -u %s -H bash -c '\''cd %s && .venv/bin/python manage.py createsuperuser'\''\n' "$APP_USER" "$PROJECT_DIR"
        fi
    else
        warn "无法确认超级管理员状态（manage.py shell 失败）；请按需自行执行："
        printf '  sudo -u %s -H bash -c '\''cd %s && .venv/bin/python manage.py createsuperuser'\''\n' "$APP_USER" "$PROJECT_DIR"
    fi
}

ensure_web_permissions() {
    local static_dir="$PROJECT_DIR/staticfiles"
    local path old_mode new_mode bad bad_access
    local -a traverse_paths=("/home" "$APP_HOME" "$APP_HOME/codes" "$PROJECT_DIR" "$static_dir")
    [[ -d "$static_dir" ]] || die "静态目录不存在：$static_dir（collectstatic 未生成？）"
    for path in "${traverse_paths[@]}"; do
        [[ -d "$path" ]] || die "权限检查失败：目录不存在 $path"
        if ! run_as_web_user test -x "$path" 2>/dev/null; then
            old_mode="$(stat -c '%a' -- "$path")"
            if ! chmod o+x -- "$path"; then
                die "无法调整目录遍历权限：chmod o+x $path（请检查只读挂载/ACL）。"
            fi
            new_mode="$(stat -c '%a' -- "$path")"
            info "为 $WEB_USER 增加遍历权限：chmod o+x $path（$old_mode -> $new_mode）"
        fi
    done
    for path in "${traverse_paths[@]}"; do
        if ! run_as_web_user test -x "$path" 2>/dev/null; then
            die "$WEB_USER 仍无法遍历 $path（可能存在 ACL 或只读文件系统）；已中止，不用 root 放宽权限。请人工检查。"
        fi
    done

    bad="$(find "$static_dir" \( -type d ! -perm -0005 -o -type f ! -perm -0004 \) -print -quit 2>/dev/null || true)"
    if [[ -n "$bad" ]]; then
        info "为 $WEB_USER 增加静态目录读取/遍历权限：chmod -R o+rX $static_dir（例如：$bad）"
        if ! chmod -R o+rX -- "$static_dir"; then
            die "无法调整静态文件权限：chmod -R o+rX $static_dir（请检查只读挂载/ACL）。"
        fi
    else
        info "staticfiles 权限已满足，无需调整。"
    fi

    if ! bad_access="$(run_as_web_user find "$static_dir" \( \( -type d ! -readable \) -o \( -type d ! -executable \) -o \( -type f ! -readable \) \) -print -quit 2>/dev/null)"; then
        die "$WEB_USER 无法检查 $static_dir（find 失败）；请检查 ACL/挂载权限。"
    fi
    if [[ -n "$bad_access" ]]; then
        die "$WEB_USER 仍无法读取静态文件：$bad_access；请检查 ACL/挂载权限后重试。"
    fi
    info "$WEB_USER 现在可以遍历父目录并读取 $static_dir。"
}

# 判断一个 Nginx 配置文件是否存在 server_name 精确包含本域名的有效指令。
# 忽略注释行；支持 server_name 指令跨行；只匹配精确的域名 token，避免误伤子域名/其它站点。
file_has_domain_server_name() {
    local file=$1
    awk -v domain="$DOMAIN" '
        function contains_domain(text,   line, n, i, parts, token) {
            line = text
            sub(/^[[:space:]]*server_name[[:space:]]+/, "", line)
            sub(/;.*/, "", line)
            gsub(/"/, "", line)
            n = split(line, parts, /[[:space:]]+/)
            for (i = 1; i <= n; i++) {
                token = parts[i]
                sub(/^\./, "", token)
                if (token == domain) return 1
            }
            return 0
        }
        {
            line = $0
            sub("#.*", "", line)
            if (in_dir) {
                buf = buf " " line
            } else if (line ~ /^[[:space:]]*server_name([[:space:]]|$)/) {
                buf = line
                in_dir = 1
            } else {
                next
            }
            if (buf ~ /;/) {
                if (contains_domain(buf)) { found = 1; exit 0 }
                in_dir = 0
                buf = ""
            }
        }
        END { exit(found ? 0 : 1) }
    ' "$file" 2>/dev/null
}

detect_old_nginx_configs() {
    OLD_NGINX_CONFIGS=()
    local dir path
    # nginx.conf：sites-enabled/* 全量 include；conf.d 只 include *.conf。
    for dir in /etc/nginx/sites-enabled /etc/nginx/conf.d; do
        [[ -d "$dir" ]] || continue
        if [[ "$dir" == "/etc/nginx/conf.d" ]]; then
            while IFS= read -r -d '' path; do
                if file_has_domain_server_name "$path"; then
                    OLD_NGINX_CONFIGS+=("$path")
                fi
            done < <(find "$dir" -maxdepth 1 \( -type f -o -type l \) -name '*.conf' -print0 2>/dev/null)
        else
            while IFS= read -r -d '' path; do
                if file_has_domain_server_name "$path"; then
                    OLD_NGINX_CONFIGS+=("$path")
                fi
            done < <(find "$dir" -maxdepth 1 \( -type f -o -type l \) -print0 2>/dev/null)
        fi
    done
}

init_nginx_backup_dir() {
    local base n
    if [[ -z "$NGINX_BACKUP_DIR" ]]; then
        base="/root/ssq-nginx-backup-$(date +%Y%m%d-%H%M%S)"
        NGINX_BACKUP_DIR="$base"
        n=1
        while [[ -e "$NGINX_BACKUP_DIR" ]]; do
            NGINX_BACKUP_DIR="${base}-${n}"
            n=$((n + 1))
        done
        install -d -m 700 -o root -g root -- "$NGINX_BACKUP_DIR"
    fi
}

# 备份一个 Nginx 配置路径（保持绝对路径结构，回滚时可直接 cp -a 到 /）。
# 若它是符号链接，同时备份链接目标（如 sites-available 中的实体配置）。
backup_nginx_path() {
    local src=$1
    local dst target abs_target
    [[ -e "$src" || -L "$src" ]] || return 0
    init_nginx_backup_dir
    dst="${NGINX_BACKUP_DIR}${src}"
    install -d -m 700 -- "$(dirname -- "$dst")"
    cp -a -- "$src" "$dst"
    if [[ -L "$src" ]]; then
        target="$(readlink -- "$src")"
        abs_target=""
        case "$target" in
            /*) abs_target="$target" ;;
            *)
                if [[ "$target" != "" ]]; then
                    if abs_target="$(cd -- "$(dirname -- "$src")" && cd -- "$(dirname -- "$target")" 2>/dev/null && pwd)"; then
                        abs_target="${abs_target}/$(basename -- "$target")"
                    else
                        abs_target=""
                    fi
                fi
                ;;
        esac
        if [[ -n "$abs_target" && ( -e "$abs_target" || -L "$abs_target" ) ]]; then
            dst="${NGINX_BACKUP_DIR}${abs_target}"
            install -d -m 700 -- "$(dirname -- "$dst")"
            cp -a -- "$abs_target" "$dst"
        fi
    fi
}

install_nginx_site() {
    local old
    detect_old_nginx_configs

    if [[ -d "$NGINX_AVAILABLE" || -d "$NGINX_ENABLED" ]]; then
        die "目标路径是目录，无法安装站点配置：$NGINX_AVAILABLE 或 $NGINX_ENABLED"
    fi

    # 先把会被替换的目标路径（旧版本/旧链接）和所有同域名旧配置完整备份。
    if [[ -e "$NGINX_AVAILABLE" || -L "$NGINX_AVAILABLE" ]]; then
        backup_nginx_path "$NGINX_AVAILABLE"
    fi
    if [[ -e "$NGINX_ENABLED" || -L "$NGINX_ENABLED" ]]; then
        backup_nginx_path "$NGINX_ENABLED"
    fi
    for old in "${OLD_NGINX_CONFIGS[@]}"; do
        backup_nginx_path "$old"
    done

    if [[ -n "$NGINX_BACKUP_DIR" ]]; then
        info "旧 Nginx 配置已完整备份到：$NGINX_BACKUP_DIR"
    else
        info "未发现同域名旧 Nginx 配置或待替换文件，无需备份。"
    fi

    for old in "${OLD_NGINX_CONFIGS[@]}"; do
        rm -f -- "$old"
        info "已禁用旧 Nginx 配置：$old"
    done
    rm -f -- "$NGINX_ENABLED" "$NGINX_AVAILABLE"
    install -m 644 -o root -g root -- "$NGINX_CONF_SRC" "$NGINX_AVAILABLE"
    ln -sfn -- "$NGINX_AVAILABLE" "$NGINX_ENABLED"
    info "已安装站点配置：$NGINX_AVAILABLE"
    info "已启用站点：$NGINX_ENABLED -> $NGINX_AVAILABLE"

    if nginx -t; then
        info "nginx -t 通过。"
    else
        warn "nginx -t 失败，开始回滚 Nginx 配置..."
        rm -f -- "$NGINX_ENABLED" "$NGINX_AVAILABLE"
        if [[ -n "$NGINX_BACKUP_DIR" && -d "$NGINX_BACKUP_DIR" ]]; then
            cp -a -- "$NGINX_BACKUP_DIR/." /
            info "已从备份恢复：$NGINX_BACKUP_DIR"
            if nginx -t; then
                info "恢复后的旧 Nginx 配置通过 nginx -t；当前运行的 Nginx 仍使用旧配置（尚未 reload）。"
            else
                warn "恢复后的旧 Nginx 配置仍未通过 nginx -t，请人工检查原配置。"
            fi
            warn "备份/恢复路径：$NGINX_BACKUP_DIR"
            warn "手动恢复命令："
            warn "  sudo rm -f '$NGINX_ENABLED' '$NGINX_AVAILABLE'"
            warn "  sudo cp -a '$NGINX_BACKUP_DIR/.' /"
            warn "  sudo nginx -t"
        else
            info "原先没有旧 Nginx 配置需要恢复；已移除新站点。"
            warn "手动清理命令：sudo rm -f '$NGINX_ENABLED' '$NGINX_AVAILABLE'"
        fi
        die "nginx -t 未通过，已回滚且未 reload Nginx。请按上面的输出修复后重试。"
    fi

    if [[ -n "$NGINX_BACKUP_DIR" ]]; then
        info "旧配置备份保留在：$NGINX_BACKUP_DIR"
        info "如需整体回滚 Nginx：sudo rm -f '$NGINX_ENABLED'; sudo cp -a '$NGINX_BACKUP_DIR/.' /; sudo nginx -t && sudo systemctl reload nginx"
    fi
}

start_services() {
    local waited=0
    info "启用并重启 $SERVICE_NAME.service..."
    systemctl enable "$SERVICE_NAME" >/dev/null 2>&1 \
        || die "systemctl enable $SERVICE_NAME 失败。"
    if ! systemctl restart "$SERVICE_NAME"; then
        systemctl status "$SERVICE_NAME" --no-pager || true
        journalctl -u "$SERVICE_NAME" -n 30 --no-pager || true
        die "$SERVICE_NAME.service 启动失败，请根据上面的日志排查。"
    fi
    while (( waited < 20 )); do
        if systemctl is-active --quiet "$SERVICE_NAME"; then
            break
        fi
        sleep 0.5
        waited=$((waited + 1))
    done
    if ! systemctl is-active --quiet "$SERVICE_NAME"; then
        systemctl status "$SERVICE_NAME" --no-pager || true
        journalctl -u "$SERVICE_NAME" -n 30 --no-pager || true
        die "$SERVICE_NAME.service 未能保持运行。"
    fi
    info "$SERVICE_NAME.service 已启用（开机自启）并处于 active。"

    info "确保 Nginx 已启用并加载新配置..."
    systemctl enable nginx >/dev/null 2>&1 || die "systemctl enable nginx 失败。"
    if systemctl is-active --quiet nginx; then
        if ! systemctl reload nginx; then
            systemctl status nginx --no-pager || true
            journalctl -u nginx -n 30 --no-pager || true
            die "Nginx reload 失败。旧配置备份在：${NGINX_BACKUP_DIR:-无}。"
        fi
    else
        if ! systemctl start nginx; then
            systemctl status nginx --no-pager || true
            journalctl -u nginx -n 30 --no-pager || true
            die "Nginx 启动失败。"
        fi
    fi
    info "Nginx 已启用（开机自启）并加载新配置。"
}

verify_http() {
    local failed=0 result d="$DOMAIN"
    info "本地回环验收（curl --resolve 指向 127.0.0.1，不依赖公网 DNS 回环）..."

    result="$(curl -sS --noproxy '*' -o /dev/null -w '%{http_code} %{redirect_url}' --max-time 20 \
        --resolve "$d:80:127.0.0.1" "http://$d/" 2>&1 || true)"
    if [[ "$result" == "301 https://$d/"* ]]; then
        info "  HTTP → HTTPS：$result"
    else
        warn "  HTTP → HTTPS 异常（期望 301 https://$d/）：${result:-无响应}"
        failed=$((failed + 1))
    fi

    result="$(curl -sS --noproxy '*' -o /dev/null -w '%{http_code} %{redirect_url}' --max-time 20 \
        --resolve "$d:443:127.0.0.1" "https://$d/" 2>&1 || true)"
    if [[ "$result" == "302 https://$d/login/"* ]]; then
        info "  HTTPS 首页：$result"
    else
        warn "  HTTPS 首页异常（期望 302 https://$d/login/）：${result:-无响应}"
        failed=$((failed + 1))
    fi

    result="$(curl -sS --noproxy '*' -o /dev/null -w '%{http_code}' --max-time 20 \
        --resolve "$d:443:127.0.0.1" "https://$d/login/" 2>&1 || true)"
    if [[ "$result" == "200" ]]; then
        info "  /login/：200"
    else
        warn "  /login/ 异常（期望 200）：${result:-无响应}"
        failed=$((failed + 1))
    fi

    result="$(curl -sS --noproxy '*' -o /dev/null -w '%{http_code}' --max-time 20 \
        --resolve "$d:443:127.0.0.1" "https://$d/admin/login/" 2>&1 || true)"
    if [[ "$result" == "200" ]]; then
        info "  /admin/login/：200"
    else
        warn "  /admin/login/ 异常（期望 200）：${result:-无响应}"
        failed=$((failed + 1))
    fi

    result="$(curl -sS --noproxy '*' -o /dev/null -w '%{http_code}' --max-time 20 \
        --resolve "$d:443:127.0.0.1" "https://$d/static/admin/css/base.css" 2>&1 || true)"
    if [[ "$result" == "200" ]]; then
        info "  /static/admin/css/base.css：200"
    else
        warn "  /static/admin/css/base.css 异常（期望 200）：${result:-无响应}"
        failed=$((failed + 1))
    fi

    if (( failed == 0 )); then
        info "基础验收检查全部通过。"
        return 0
    fi
    warn "基础验收共有 $failed 项未通过。"
    return 1
}

print_summary() {
    cat <<EOF
============================================================
$DOMAIN 部署流程结束
  访问地址：https://$DOMAIN/
  管理后台：https://$DOMAIN/admin/
  生成登录链接：登录管理后台 →「登录链接」→「登录链接管理」，或执行：
    sudo -u $APP_USER -H bash -c 'cd $PROJECT_DIR && .venv/bin/python manage.py create_login_link --base-url https://$DOMAIN'
    如尚无 admin 账号，请先执行上面打印的 createsuperuser 命令（脚本不会代设密码）。
  查看服务：sudo systemctl status $SERVICE_NAME --no-pager
  重启应用：sudo systemctl restart $SERVICE_NAME
  重载 Nginx：sudo nginx -t && sudo systemctl reload nginx
  查看日志：sudo journalctl -u $SERVICE_NAME -n 100 --no-pager
            sudo tail -n 50 /var/log/nginx/ssq.access.log
  环境文件：$ENV_FILE（权限 600 root:root；旧文件备份：${ENV_BACKUP_FILE:-无}）
  证书来源（$SSL_SOURCE）：$SSL_CERT
            $SSL_KEY（私钥目标权限 600）
  证书稳定链接：$SSL_DIR/fullchain.pem、$SSL_DIR/privkey.pem
  旧 Nginx 备份：${NGINX_BACKUP_DIR:-无（原先没有同域名旧配置或待替换文件）}
  旧 systemd 单元备份：${SERVICE_BACKUP_FILE:-无（原先没有 ssq.service）}
  已停止本项目的旧 manage.py runserver；如仍发现 8080 监听，请人工确认。
  回滚提示：旧 Nginx 配置可用 sudo cp -a '<备份目录>/.' / 恢复；详见脚本输出和教程第 10 节。
============================================================
EOF
}

main() {
    parse_args "$@"
    if (( DRY_RUN == 1 )); then
        print_dry_run
        return 0
    fi
    require_root
    umask 022

    step "0/10 预检查"
    preflight

    step "1/10 检查虚拟环境与生产依赖"
    ensure_venv_and_requirements

    step "2/10 备份并更新环境文件"
    prepare_env_file

    step "3/10 校验证书并创建稳定符号链接"
    prepare_ssl

    step "4/10 停止本项目旧的 runserver"
    stop_old_runserver

    step "5/10 安装 systemd 服务单元"
    install_service_unit

    step "6/10 迁移数据库、收集静态文件与系统检查"
    run_manage_commands

    step "7/10 检查静态文件访问权限"
    ensure_web_permissions

    step "8/10 备份旧 Nginx 配置并安装站点"
    install_nginx_site

    step "9/10 启用并重启服务、重载 Nginx"
    start_services

    step "10/10 基础验收"
    if ! verify_http; then
        print_summary
        die "基础验收检查未全部通过；配置与服务已写入，请按上面的提示排查（不要删除 db.sqlite3）。"
    fi
    print_summary
}

# 被 source 时只加载函数（本地测试 env 合并逻辑），只有直接执行才运行 main。
if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
    main "$@"
fi
