#!/bin/bash
# ============================================================

set -Eeuo pipefail
umask 077
# Epic Kiosk - 自动驾驶领取系统（本地部署版）
# ============================================================
# GitHub: https://github.com/10000ge10000/epic-kiosk
# 公益站点: https://epic.910501.xyz/
# ============================================================
#
# 使用方式：
#   1. 克隆项目后，在项目目录执行: ./install.sh
#   2. 私有仓库请先完成授权克隆，再在项目目录运行脚本。
#
# ============================================================

# 颜色定义
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
CYAN='\033[0;36m'
NC='\033[0m'

# 打印标题
print_header() {
    echo -e "${CYAN}"
    echo "============================================"
    echo "   Epic Kiosk - 自动驾驶领取系统"
    echo "   本地部署版"
    echo "============================================"
    echo -e "${NC}"
}

print_step() {
    echo -e "\n${GREEN}▶ $1${NC}\n"
}

print_info() {
    echo -e "${BLUE}[INFO]${NC} $1"
}

print_success() {
    echo -e "${GREEN}[OK]${NC} $1"
}

print_warning() {
    echo -e "${YELLOW}[WARN]${NC} $1"
}

print_error() {
    echo -e "${RED}[ERROR]${NC} $1"
}

# 检查系统架构
check_arch() {
    ARCH=$(uname -m)
    case $ARCH in
        x86_64|amd64)
            print_success "系统架构: x86_64"
            ;;
        aarch64|arm64)
            print_success "系统架构: ARM64"
            ;;
        *)
            print_error "不支持的架构: $ARCH"
            exit 1
            ;;
    esac
}

# 检查 Docker 是否安装
check_docker() {
    if command -v docker &> /dev/null; then
        DOCKER_VERSION=$(docker --version 2>/dev/null || echo "未知版本")
        print_success "Docker: $DOCKER_VERSION"
        return 0
    else
        return 1
    fi
}

# 检查 Docker Compose 是否可用
check_docker_compose() {
    if docker compose version &> /dev/null; then
        COMPOSE_VERSION=$(docker compose version --short 2>/dev/null || echo "已安装")
        print_success "Docker Compose: $COMPOSE_VERSION"
        return 0
    else
        return 1
    fi
}

# 显示 Docker 安装命令
show_docker_install_commands() {
    echo ""
    echo -e "${YELLOW}请先安装 Docker，以下是一键安装命令：${NC}"
    echo ""
    echo -e "${CYAN}【国内服务器】${NC}"
    echo -e "  curl -fsSL https://get.docker.com | bash -s docker --mirror Aliyun"
    echo ""
    echo -e "${CYAN}【海外服务器】${NC}"
    echo -e "  curl -fsSL https://get.docker.com | bash"
    echo ""
    echo -e "${YELLOW}安装完成后，请重新运行此脚本${NC}"
    echo ""
}

# 检查是否在项目目录中
check_project_directory() {
    # 检查关键文件是否存在
    if [ -f "docker-compose.yml" ] && [ -f "Dockerfile" ] && [ -f "Dockerfile.worker" ]; then
        return 0
    else
        return 1
    fi
}

# 克隆项目（仅在非项目目录时执行）
clone_project() {
    print_step "获取项目代码"

    # 如果已经在项目目录中，跳过克隆
    if check_project_directory; then
        print_success "已在项目目录中，跳过克隆"
        PROJECT_DIR=$(pwd)
        return 0
    fi

    # 检查 git
    if ! command -v git &> /dev/null; then
        print_info "安装 git..."
        if command -v apt-get &> /dev/null; then
            sudo apt-get update -qq && sudo apt-get install -y -qq git
        elif command -v yum &> /dev/null; then
            sudo yum install -y -q git
        fi
    fi

    # 检测是否通过 curl | bash 运行（管道模式）
    if [ -t 0 ]; then
        # 交互模式：询问用户部署目录
        echo -e "${CYAN}请选择部署位置：${NC}"
        echo "  1) 当前目录 ($(pwd))"
        echo "  2) 自定义路径"
        echo ""
        read -p "请选择 [1/2, 默认1]: " choice < /dev/tty
        choice=${choice:-1}

        case $choice in
            1)
                PROJECT_DIR=$(pwd)
                ;;
            2)
                read -p "请输入部署路径: " custom_path < /dev/tty
                if [ -z "$custom_path" ]; then
                    print_error "路径不能为空"
                    exit 1
                fi
                PROJECT_DIR="$custom_path"
                mkdir -p "$PROJECT_DIR"
                ;;
            *)
                print_error "无效选择"
                exit 1
                ;;
        esac

        print_info "部署目录: $PROJECT_DIR"

        # 检查目录是否已有项目
        if [ -d "$PROJECT_DIR/.git" ]; then
            print_warning "目录 $PROJECT_DIR 已有 Git 项目"
            read -p "是否更新代码? [Y/n]: " update_code < /dev/tty
            update_code=${update_code:-Y}

            if [[ "$update_code" =~ ^[Yy]$ ]]; then
                cd "$PROJECT_DIR"
                git pull --ff-only origin main
            fi
        else
            # 目录不为空且不是 Git 项目，创建子目录
            if [ "$(ls -A "$PROJECT_DIR" 2>/dev/null)" ]; then
                print_info "当前目录不为空，创建 epic-kiosk 子目录..."
                PROJECT_DIR="$PROJECT_DIR/epic-kiosk"
            fi
            print_info "克隆项目到 $PROJECT_DIR ..."
            git clone -b main https://github.com/10000ge10000/epic-kiosk.git "$PROJECT_DIR"
        fi
    else
        # 管道模式：自动创建目录并克隆
        PROJECT_DIR="$(pwd)/epic-kiosk"
        print_info "管道模式：自动创建目录 $PROJECT_DIR"

        if [ -d "$PROJECT_DIR/.git" ]; then
            print_info "更新现有项目..."
            cd "$PROJECT_DIR" && git pull --ff-only origin main
        else
            print_info "克隆项目..."
            git clone -b main https://github.com/10000ge10000/epic-kiosk.git "$PROJECT_DIR"
        fi
    fi

    cd "$PROJECT_DIR"
    print_success "项目准备完成"
}

# API Key 配置向导
configure_api_key() {
    print_step "配置 SiliconFlow API Key"

    echo -e "${CYAN}SiliconFlow 是什么？${NC}"
    echo "  SiliconFlow 是国内常用的 OpenAI 兼容模型 API 平台，兼容 /v1/chat/completions 接口"
    echo "  本项目默认使用 SiliconFlow 的文本模型和视觉模型处理流程判断与 hCaptcha"
    echo ""
    echo -e "${GREEN}获取 API Key 步骤：${NC}"
    echo ""
    echo -e "${CYAN}1. 访问 SiliconFlow 分享链接${NC}"
    echo -e "   ${YELLOW}https://cloud.siliconflow.cn/i/OVI2n57p${NC}"
    echo ""
    echo -e "${CYAN}2. 登录 SiliconFlow 账号${NC}"
    echo "   如果页面要求验证，请按 SiliconFlow 当前流程完成验证"
    echo ""
    echo -e "${CYAN}3. 创建 API Key${NC}"
    echo "   进入 API Key 管理页创建新密钥"
    echo "   访问 https://cloud.siliconflow.cn/i/OVI2n57p"
    echo "   复制生成的密钥（通常以 sk- 开头）；通过分享链接注册认证后，双方可获得 16 元代金券"
    echo ""

    # 重复安装优先保留现有密钥，不把秘密写回 .env。
    if [[ -s /etc/epic-kiosk/secrets/captcha_siliconflow_api_key ]]; then
        API_KEY=""
        print_success "保留已有服务密钥"
        return
    fi
    if [ -f ".env" ]; then
        current_key=$(sed -n 's/^API_KEY=//p' .env | head -1)
        if [[ "$current_key" =~ ^sk- && "$current_key" != "sk-xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx" ]]; then
            print_success "已检测到现有 API Key"
            read -p "是否使用现有 Key? [Y/n]: " use_existing < /dev/tty
            use_existing=${use_existing:-Y}

            if [[ "$use_existing" =~ ^[Yy]$ ]]; then
                API_KEY="$current_key"
                return 0
            fi
        fi
    fi

    # 输入 API Key（从 /dev/tty 读取，支持 curl | bash 管道运行）
    while true; do
        echo ""
        read -s -p "请输入你的 SiliconFlow API Key (sk-xxx): " api_key < /dev/tty
        echo ""

        if [[ -z "$api_key" ]]; then
            print_error "API Key 不能为空"
            continue
        fi

        if [[ ! "$api_key" =~ ^sk- ]]; then
            print_warning "SiliconFlow API Key 通常以 sk- 开头，请确认"
        fi

        read -p "确认无误? [Y/n]: " confirm_key < /dev/tty
        confirm_key=${confirm_key:-Y}

        if [[ "$confirm_key" =~ ^[Yy] ]]; then
            API_KEY="$api_key"
            break
        fi
    done

    print_success "API Key 已设置"
}

# 配置并启动服务
deploy_service() {
    print_step "部署服务"

    cd "$PROJECT_DIR"

    # 密钥写入仓库外的只读 secret 文件，.env 只保存路径和非敏感配置。
    print_info "配置加密密钥和 API secret..."
    if [ -f ".env.example" ] && [ ! -f ".env" ]; then
        cp .env.example .env
    fi

    if [ -f ".env" ]; then
        secret_dir="/etc/epic-kiosk/secrets"
        install -d -m 0700 "$secret_dir"
        if [[ -n "$API_KEY" ]]; then
            printf '%s' "$API_KEY" > "$secret_dir/captcha_siliconflow_api_key"
        fi
        # Compose 对已声明的可选文件同样会检查挂载源。未配置时只创建空文件。
        if [[ ! -e "$secret_dir/captcha_gemini_api_key" ]]; then
            touch "$secret_dir/captcha_gemini_api_key"
        fi
        sed -i '/^API_KEY=/d' .env
        if [ ! -s "$secret_dir/captcha_nvidia_api_key" ]; then
            read -s -p "请输入 NVIDIA API Key: " nvidia_key < /dev/tty
            echo ""
            [ -n "$nvidia_key" ] || { print_error "NVIDIA API Key 不能为空"; exit 1; }
            printf '%s' "$nvidia_key" > "$secret_dir/captcha_nvidia_api_key"
        fi
        [ -s "$secret_dir/internal_api_token" ] || openssl rand -hex 32 > "$secret_dir/internal_api_token"
        if [ ! -s "$secret_dir/epic_credential_keys" ]; then
            openssl rand -base64 32 | tr '+/' '-_' | tr -d '\n' > "$secret_dir/epic_credential_keys"
        fi
        for file in internal_api_token epic_credential_keys captcha_gemini_api_key \
                    captcha_siliconflow_api_key captcha_nvidia_api_key; do
            chown 1002:1002 "$secret_dir/$file"
            chmod 0600 "$secret_dir/$file"
        done
        chmod 0600 .env
        print_success "Secret 已写入 /etc/epic-kiosk/secrets"
    else
        print_error ".env 不存在且无法创建"
        exit 1
    fi

    # Web/worker 以固定 UID 1002 运行，宿主机持久化目录必须归该 UID 所有。
    install -d -o 1002 -g 1002 -m 0700 \
        data data/images data/logs data/runtime data/user_data
    # 只准备本程序拥有的目录。保留现有 Redis 数据、账号文件及其权限。
    if [[ ! -d data/redis ]]; then
        install -d -o 999 -g 999 -m 0700 data/redis
    fi

    # 本地构建并启动（不拉取云端镜像）
    print_info "开始构建镜像（首次约需 5-10 分钟）..."
    print_info "正在构建 Web 服务..."
    GIT_SHA="$(git rev-parse --short HEAD 2>/dev/null || echo unknown)"
    if [[ "$GIT_SHA" != unknown ]] && ! git diff --quiet HEAD --; then
        GIT_SHA="$GIT_SHA-dirty"
    fi
    BUILD_TIME="$(date -u +%FT%TZ)"
    export GIT_SHA BUILD_TIME
    docker compose config --quiet
    docker compose build web

    print_info "正在构建 Worker 服务..."
    docker compose build worker

    # 启动服务
    print_info "启动服务..."
    if ! docker compose up -d --wait --wait-timeout 180; then
        print_error "容器启动或健康检查失败"
        docker compose ps
        return 1
    fi
    print_success "所有核心服务已通过健康检查"
}

# 显示完成信息
show_complete() {
    echo ""
    echo -e "${GREEN}============================================${NC}"
    echo -e "${GREEN}   部署完成！${NC}"
    echo -e "${GREEN}============================================${NC}"
    echo ""
    echo -e "${CYAN}项目目录:${NC} $PROJECT_DIR"
    echo ""
    echo -e "${CYAN}访问地址:${NC}"
    echo -e "  本机反代上游: ${YELLOW}http://127.0.0.1:18000${NC}"
    echo -e "  ${YELLOW}18000 端口仅监听回环地址，请通过 HTTPS 反向代理访问。${NC}"
    echo ""
    echo -e "${CYAN}常用命令:${NC}"
    echo "  查看状态: cd $PROJECT_DIR && docker compose ps"
    echo "  查看日志: docker logs epic-worker -f"
    echo "  重启服务: cd $PROJECT_DIR && docker compose restart"
    echo "  更新代码: cd $PROJECT_DIR && git pull --ff-only && ./scripts/safe_deploy.sh"
    echo ""
    echo -e "${CYAN}相关链接:${NC}"
    echo "  公益站点: https://epic.910501.xyz/"
    echo "  GitHub: https://github.com/10000ge10000/epic-kiosk"
    echo "  B 站: https://space.bilibili.com/59438380"
    echo ""
}

# 主函数
main() {
    print_header
    if [[ "${1:-}" == --check ]]; then
        check_project_directory || { print_error "请在项目目录执行检查"; exit 2; }
        docker compose version >/dev/null
        if [[ -f .env ]]; then
            docker compose config --quiet
        else
            docker compose --env-file .env.example config --quiet
        fi
        print_success "Compose 配置可解析，未启动服务或写入密钥"
        return 0
    fi
    [[ $# -eq 0 ]] || { print_error "仅支持 --check 或无参数安装"; exit 2; }

    # 检查系统架构
    print_step "系统检查"
    check_arch

    # 检查 Docker
    print_info "检查 Docker..."
    if ! check_docker; then
        print_error "未检测到 Docker"
        show_docker_install_commands
        exit 1
    fi

    # 检查 Docker Compose
    print_info "检查 Docker Compose..."
    if ! check_docker_compose; then
        print_error "Docker Compose 不可用"
        print_info "请更新 Docker 到最新版本"
        exit 1
    fi

    # 克隆或确认项目目录
    clone_project
    check_project_directory || { print_error "目标目录不包含项目文件"; exit 1; }

    # 配置 API Key
    configure_api_key

    # 部署服务
    deploy_service

    # 完成
    show_complete
}

# 运行
main "$@"
