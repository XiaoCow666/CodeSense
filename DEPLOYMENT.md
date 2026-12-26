# CodeSense 部署指南

这份文档面向把 CodeSense 部署到一台 Linux 服务器的场景。推荐拓扑是 Nginx 终止 HTTPS，Gunicorn 运行 Flask，MySQL 保存正式数据，Redis 保存多进程会话；C++ 评测和 AI 服务由应用按需调用。

~~~text
浏览器 ── HTTPS ──> Nginx ── HTTP ──> Gunicorn :5000
                                      ├── MySQL
                                      ├── Redis（推荐）
                                      ├── g++ / C++17 评测
                                      └── 智谱或 OpenAI API
~~~

仓库当前没有 Dockerfile 或官方容器镜像。若使用 Docker，需要额外设计数据库、密钥、上传目录、会话、队列和代码执行隔离。

## 1. 上线前的硬性要求

- 仍受 Python 官方安全维护的 Python 3.11+、g++ 和可写的应用目录；
- 生产环境必须设置 DATABASE_URL 和长度至少 32 个字符的随机 SECRET_KEY；
- AI 功能至少配置 ZHIPU_API_KEY 或 OPENAI_API_KEY；不配置时基础页面仍可启动，但 AI 功能不可用；
- 密码找回邮件需要配置 MAIL_SERVER、MAIL_PORT、MAIL_USERNAME、MAIL_PASSWORD 和 MAIL_DEFAULT_SENDER；未配置邮件时，管理员仍可生成一次性重置链接；
- 生产 HTTPS 必须使用 SECURE_COOKIES=true；Nginx → Gunicorn 拓扑使用 TRUST_PROXY_HEADERS=true 和 PROXY_FIX_HOPS=1；
- 生产环境保持 `LOCAL_CODE_EXECUTION_ENABLED=false`。在隔离的判题进程中配置下面的容器执行器。未配置可用执行器时，有用例的 C/C++ 提交暂缓评分，AI 评价不能代替测试成绩。

### 判题配置与失败恢复

1. 使用独立低权限 Linux 账户运行 RQ 提交评测 worker。确保该账户能运行 `/usr/bin/podman`（rootless），支持 cgroup v2 资源限额、容器超时和可执行文件挂载。临时目录需允许执行。Web 和 worker 共享队列和正式数据库配置，学生程序不接收这些配置。
2. 在评测账户下预置经审核的本地镜像，包含 `/bin/sh`、`g++`、`cat`、C++17 头文件及运行库。用 `podman image inspect --format '{{.Id}}' 镜像名` 取得完整 64 位十六进制镜像 ID，配置 worker 的 `SUBMISSION_JUDGE_IMAGE` 并重启。程序仅使用本地镜像，容器禁网，每个用例单独运行。启用镜像后启动失败不会回退到宿主机编译。
3. 生产继续配置 `ZHIPU_API_KEY` 和相应模型。`SUBMISSION_AI_MAX_TOKENS` 控制分项 JSON 输出预算，默认 4096。无需把本地联调密钥复制到生产。
4. 先在预发布环境核对正确、部分通过、编译错误、超时、AI 不可用和容器不可用的结果。确认评测账户有实际运行权限，按用例数量为 `SUBMISSION_EVALUATION_JOB_TIMEOUT` 留足编译、容器启动和 AI 处理时间。
5. 经教师确认当前测试用例适用于历史提交后，在相同评测账户和应用环境下执行 `python -m tasks.regrade_submission 提交编号`。仅处理状态为 `failed` 且尚无成绩的单条记录，保留原提交时间、代码和历史事件。已评分或正在评测的记录会跳过。该命令默认加载生产配置，测试时明确指定 `CODESENSE_CONFIG=testing` 并使用独立测试数据库。

提交 worker 启动时会实际编译并运行一个内置 C++17 用例。重启后检查 `journalctl -u codesense-submission-worker`，确认本次启动记录了 `Submission judge smoke passed`。该检查同时验证服务配置、镜像、编译和执行权限。`/readyz` 只验证 Web 依赖。也可以在与 worker 相同的账户、环境变量及 systemd 限制下运行 `python -m tasks.submission_worker --check-judge`，退出码为 0 才表示通过。检查只使用固定样例，无需创建作业或提交记录。

使用 systemd `PrivateTmp` 时，为提交 worker 设置一个仅该账户可写、容器运行时可见的 `TMPDIR`。确认该账户拥有独立的 subuid/subgid 范围，用户实例获得 `cpu`、`memory`、`pids` 控制器，并在 worker 环境中配置该用户的运行目录和会话总线。将镜像 ID 配在提交 worker 的专属服务环境中。

## 2. 首次部署

以下命令以 Ubuntu/Debian 为例：

~~~bash
sudo apt update
sudo apt install -y python3-venv g++ nginx mysql-client redis-server

sudo mkdir -p /srv/codesense
sudo chown "$USER":"$USER" /srv/codesense
git clone https://github.com/XiaoCow666/CodeSense.git /srv/codesense
cd /srv/codesense

python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -r requirements.txt

cp .env.example .env
chmod 600 .env
~~~

确认编译器：

~~~bash
g++ --version
~~~

## 3. 创建数据库

生产配置要求 DATABASE_URL。MySQL 用户和密码请通过服务器密钥管理或受限环境变量提供，不要写进 Git：

~~~sql
CREATE DATABASE codesense CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;
CREATE USER 'codesense'@'127.0.0.1' IDENTIFIED BY 'replace-with-a-long-password';
GRANT ALL PRIVILEGES ON codesense.* TO 'codesense'@'127.0.0.1';
FLUSH PRIVILEGES;
~~~

在 .env 中填写：

~~~dotenv
FLASK_CONFIG=production
DATABASE_URL=mysql+pymysql://codesense:replace-with-a-long-password@127.0.0.1:3306/codesense?charset=utf8mb4
SECRET_KEY=replace-with-a-random-32-byte-secret

ZHIPU_API_KEY=your_server_side_key
OPENAI_API_KEY=

# 密码找回邮件；密钥只放在服务器环境变量或受限配置文件中，不要提交到 Git
MAIL_SERVER=smtp.example.com
MAIL_PORT=587
MAIL_USERNAME=codesense@example.com
MAIL_PASSWORD=replace-with-smtp-password
MAIL_USE_TLS=true
MAIL_USE_SSL=false
MAIL_DEFAULT_SENDER=codesense@example.com
MAIL_TIMEOUT_SECONDS=10
APP_BASE_URL=https://codesense.example.com
PASSWORD_RESET_TOKEN_TTL_MINUTES=30
PASSWORD_RESET_REQUEST_INTERVAL_SECONDS=60

AUTO_INIT_DB=0
DB_ENSURE_INDEXES=0
SECURE_COOKIES=true
TRUST_PROXY_HEADERS=true
PROXY_FIX_HOPS=1
REDIS_URL=redis://127.0.0.1:6379/0
~~~

如果密码包含 @、:、/ 或 #，需要先进行 URL 编码，否则 SQLAlchemy 可能无法解析连接串。

### 单机试点的并发选择

仓库内的后台任务仍是进程内队列。小规模试点可以先使用一个 Web worker：

~~~dotenv
WEB_CONCURRENCY=1
WEB_THREADS=4
ASYNC_TASKS_ENABLED=1
~~~

如果启用多个 worker 或多台机器，建议使用 Redis 会话，并把后台任务迁移到独立队列后再关闭进程内任务；不要把多个 worker 的本地队列当成共享队列。

## 4. 初始化数据库并启动 Gunicorn

首次部署和数据库结构变更时，先运行一次维护命令：

~~~bash
cd /srv/codesense
source .venv/bin/activate
python database_maintenance.py
~~~

它会使用生产 DATABASE_URL 建表、补历史列和维护索引，不会启动 Web 服务或后台 AI 任务。
本次版本会创建 `password_reset_tokens` 表；执行前请完成生产数据库备份。

手动启动生产 WSGI：

~~~bash
cd /srv/codesense
source .venv/bin/activate
gunicorn -c gunicorn_config.py wsgi:application
~~~

默认监听 127.0.0.1:5000。[wsgi.py](wsgi.py) 会在没有显式设置时选择 production 配置；[gunicorn_config.py](gunicorn_config.py) 已包含 worker、线程、超时和日志配置。

## 5. 使用 Systemd 常驻

创建 /etc/codesense/codesense.env，内容与项目 .env 相同，权限设置为 600。然后创建 /etc/systemd/system/codesense.service：

~~~ini
[Unit]
Description=CodeSense Flask application
After=network.target mysql.service redis-server.service

[Service]
User=codesense
Group=www-data
WorkingDirectory=/srv/codesense
EnvironmentFile=/etc/codesense/codesense.env
ExecStart=/srv/codesense/.venv/bin/gunicorn -c /srv/codesense/gunicorn_config.py wsgi:application
Restart=always
RestartSec=5
PrivateTmp=true

[Install]
WantedBy=multi-user.target
~~~

创建运行用户并启动：

~~~bash
sudo useradd --system --home /srv/codesense --shell /usr/sbin/nologin codesense
sudo chown -R codesense:www-data /srv/codesense
sudo chmod 600 /etc/codesense/codesense.env
sudo systemctl daemon-reload
sudo systemctl enable --now codesense
sudo systemctl status codesense --no-pager
~~~

logs/、uploads/、flask_session/ 等目录只授予应用用户所需权限，不要使用全局可写权限。

## 6. 配置 Nginx 和 HTTPS

创建 /etc/nginx/sites-available/codesense：

~~~nginx
server {
    listen 80;
    server_name codesense.example.com;

    client_max_body_size 16m;

    location / {
        proxy_pass http://127.0.0.1:5000;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Host $host;
        proxy_set_header X-Forwarded-Port $server_port;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_read_timeout 180s;
        proxy_buffering off;
    }
}
~~~

启用配置并申请证书：

~~~bash
sudo ln -s /etc/nginx/sites-available/codesense /etc/nginx/sites-enabled/codesense
sudo nginx -t
sudo systemctl reload nginx

# 已将域名解析到本机后，再按实际域名申请证书
sudo certbot --nginx -d codesense.example.com
~~~

proxy_buffering off 对 SSE/流式响应很重要；HTTPS 启用后，确认 .env 中的安全 Cookie 和代理头设置仍然正确。

## 7. 验证部署

应用提供两个探针：

~~~bash
curl -i https://codesense.example.com/healthz
curl -i https://codesense.example.com/readyz
~~~

- /healthz：轻量存活检查，不访问数据库；
- /readyz：检查数据库是否可用，不就绪时返回 HTTP 503。

再验证：登录（用户名、内部账号 ID、学号和邮箱均可）、忘记密码邮件重置、管理员生成无邮箱账号的重置链接、学生体验、教师体验、C++ 编译评测、AI 失败/重试状态、文件上传和 SSE/流式响应。没有 AI Key 时，不要把“AI 不可用”误判为网站整体故障。

## 8. 发布新版本

~~~bash
cd /srv/codesense
git pull --ff-only origin main
source .venv/bin/activate
python -m pip install -r requirements.txt
python database_maintenance.py
sudo systemctl restart codesense

curl -fsS https://codesense.example.com/healthz
curl -fsS https://codesense.example.com/readyz
~~~

每次发布前记录 Git commit。新版本启动失败时，先停止继续重启，查看日志并恢复到上一个已验证版本，再处理数据库或环境变量问题。

### 8.1 使用 GitHub Actions 自动部署到阿里云 ECS

仓库中的 GitHub Actions 部署工作流只在 `main` 的推送版本通过 `Test CodeSense` 后运行。生产凭证放在 GitHub 的 `production` 环境中；PR 测试任务不会获得这些凭证。服务器通过独立的 `codesense-deploy` SSH 用户接收部署请求，该账号只能调用固定部署脚本和重启 CodeSense 服务。

当前 ECS 使用以下固定目录和服务：

- 代码目录：`/var/www/codesense`
- Python 环境：`/opt/codesense/venv`
- Web 服务：`codesense`
- RQ 服务：`codesense-ability-worker`、`codesense-submission-worker`
- Gunicorn 本机端口：`8000`

#### 服务器一次性设置

先在可信电脑生成专用的 Ed25519 SSH 密钥对。私钥只保存为 GitHub `production` 环境密钥；服务器仅保存公钥。不要使用阿里云 AccessKey 或 ECS 管理员 SSH 密钥作为 Actions 凭证。

通过阿里云 Workbench 以管理员身份连接 ECS，然后执行以下设置。把 `ops/codesense-github-deploy.sh` 和 `ops/codesense-deploy-runtime.sh` 放到服务器临时目录后，再安装为 root 所有的固定文件：

~~~bash
sudo useradd --system --create-home --home-dir /var/lib/codesense-deploy --shell /bin/bash codesense-deploy
sudo passwd --lock codesense-deploy
sudo install -o root -g root -m 0755 /tmp/codesense-github-deploy.sh /usr/local/sbin/codesense-github-deploy
sudo install -o root -g root -m 0644 /tmp/codesense-deploy-runtime.sh /usr/local/lib/codesense-deploy-runtime.sh

sudo setfacl -R -m u:codesense-deploy:rwX /opt/codesense/venv
sudo find /opt/codesense/venv -type d -exec setfacl -m d:u:codesense-deploy:rwX {} +

sudo tee /etc/sudoers.d/codesense-github-deploy >/dev/null <<'SUDOERS'
codesense-deploy ALL=(root) NOPASSWD: /usr/local/sbin/codesense-github-deploy
SUDOERS
sudo chmod 0440 /etc/sudoers.d/codesense-github-deploy
sudo visudo -cf /etc/sudoers.d/codesense-github-deploy
~~~

Create the SSH key directory and add the generated public key as one line. Replace `<PUBLIC_KEY>` with the full `ssh-ed25519 ...` public-key line:

~~~bash
sudo install -d -o codesense-deploy -g codesense-deploy -m 0700 /var/lib/codesense-deploy/.ssh
sudo tee /var/lib/codesense-deploy/.ssh/authorized_keys >/dev/null <<'KEY'
command="/usr/bin/sudo -n /usr/local/sbin/codesense-github-deploy",no-agent-forwarding,no-port-forwarding,no-pty,no-user-rc,no-X11-forwarding <PUBLIC_KEY>
KEY
sudo chown codesense-deploy:codesense-deploy /var/lib/codesense-deploy/.ssh/authorized_keys
sudo chmod 0600 /var/lib/codesense-deploy/.ssh/authorized_keys
~~~

Check that `codesense-deploy` cannot read `/var/www/codesense/.env` or write to application data directories, and can write only to the Python virtual environment. The deploy key does not provide an interactive shell or port forwarding. Keep inbound TCP 22 limited to the approved GitHub Actions egress ranges or use a private runner path; do not open SSH to every source address.

#### GitHub production environment

Create a `production` environment and restrict deployments to protected branches. Add these environment variables:

| Name | Value |
| --- | --- |
| `ECS_SSH_HOST` | ECS public IP or SSH hostname |
| `ECS_SSH_PORT` | `22` |
| `ECS_SSH_USER` | `codesense-deploy` |

Add these environment secrets:

| Name | Value |
| --- | --- |
| `ECS_SSH_PRIVATE_KEY` | Private half of the dedicated Ed25519 key |
| `ECS_KNOWN_HOSTS` | The verified SSH host-key line for this ECS |

The workflow pins the server host key and passes the tested commit SHA over standard input. The server rejects a SHA unless it is still the current `main` tip, so a delayed or stale test run cannot roll production back. The root-owned fixed wrapper fast-forwards the existing checkout, then uses a root-owned runtime helper to install dependencies as `codesense-deploy`, run database maintenance as `codesense`, restart the current services, and check `/healthz` and `/readyz`. The deploy account has no direct service-control or general user-switching permission. Systemd unit-file changes remain a separate administrator-reviewed step.

## 9. 日志、备份与排障

~~~bash
sudo journalctl -u codesense -n 200 --no-pager
sudo tail -n 200 /var/log/nginx/error.log
sudo systemctl status redis-server --no-pager
~~~

至少备份：

- MySQL 数据库；
- 业务需要保留的 uploads/；
- 版本号、Git commit 和部署配置；
- 密钥的受控备份，不要把密钥备份放进仓库。

常见问题：

| 现象 | 检查顺序 |
| --- | --- |
| 502 Bad Gateway | systemctl status codesense、Gunicorn 监听端口、Nginx proxy_pass |
| /healthz 正常但 /readyz 503 | DATABASE_URL、MySQL 用户权限、网络和连接池 |
| 登录后会话丢失 | Redis 是否可用、REDIS_URL、HTTPS 下 SECURE_COOKIES 和代理头 |
| AI 请求失败 | AI Key、provider 顺序、网络出口、应用日志；查看页面失败/重试状态 |
| C++ 评测失败 | g++ --version、临时目录权限、超时/输出限制和沙箱边界 |
| 页面资源或 SSE 异常 | Nginx HTTPS 头、proxy_buffering off、proxy_read_timeout |

## 10. 发布前清单

- [ ] 生产环境使用随机 SECRET_KEY，且密钥文件权限为 600。
- [ ] DATABASE_URL 指向正式数据库，已完成备份和恢复演练。
- [ ] database_maintenance.py 已成功执行，/readyz 返回 200。
- [ ] APP_BASE_URL 和 SMTP 配置已验证；已用测试账号完成一次邮件重置和一次管理员兜底重置。
- [ ] g++ 已安装，代码执行目录权限和资源限制已复核。
- [ ] Nginx 已启用 HTTPS、代理头和流式响应配置。
- [ ] Redis/会话策略与 worker 数量匹配。
- [ ] 未把 .env、API Key、个人数据、生产日志或数据库文件提交到 Git。
- [ ] 已明确 AI 辅导不是人工教师替代品，代码评测隔离也不是完整的恶意代码防护。

## 相关入口

- [主 README](README.md)
- [英文 README](README.en.md)
- [环境变量模板](.env.example)
- [性能与容量评估](PERFORMANCE_CAPACITY.md)
- [GitHub Pages 发布源配置](https://docs.github.com/en/pages/getting-started-with-github-pages/configuring-a-publishing-source-for-your-github-pages-site?apiVersion=2022-11-28)
