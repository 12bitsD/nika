<div align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/12bitsD/nika/main/docs/assets/nika-hero-dark.svg">
    <img src="https://raw.githubusercontent.com/12bitsD/nika/main/docs/assets/nika-hero.svg" alt="Nika — 跑在本机的单人 AI 助理" width="960">
  </picture>
  <br>
  <p>
    <img src="https://img.shields.io/badge/Python-3.11%2B-3776AB?style=flat-square" alt="Python 3.11+">
    <img src="https://img.shields.io/badge/版本-0.2.0-5f5b54?style=flat-square" alt="Version 0.2.0">
    <img src="https://img.shields.io/badge/平台-macOS%20%C2%B7%20Linux%20%C2%B7%20Windows-5f5b54?style=flat-square" alt="macOS, Linux and Windows">
    <a href="https://github.com/12bitsD/nika/blob/main/LICENSE"><img src="https://img.shields.io/badge/开源协议-MIT-2e7d4f?style=flat-square" alt="MIT License"></a>
  </p>
  <p>
    <a href="#%E4%BD%BF%E7%94%A8%E5%9C%BA%E6%99%AF">使用场景</a> ·
    <a href="#%E5%BF%AB%E9%80%9F%E5%BC%80%E5%A7%8B">快速开始</a> ·
    <a href="#%E5%AE%89%E5%85%A8%E9%A1%BB%E7%9F%A5">安全须知</a> ·
    <a href="#%E5%B7%A5%E4%BD%9C%E5%8E%9F%E7%90%86%E4%B8%8E%E5%88%86%E8%BA%AB">工作原理</a> ·
    <a href="#%E5%B8%B8%E8%A7%81%E9%97%AE%E9%A2%98">常见问题</a>
  </p>
</div>

# Nika

Nika 是跑在你自己电脑或服务器上的单人 AI 助理。在飞书或浏览器里发一句话，它能帮你查资料、改文档、写代码、跑本机命令、管日程待办，并记住你的长期偏好。

| 30 秒速览 | 一句话说明 |
| --- | --- |
| **这是什么** | 一个住在飞书和网页里的私人助理，背后有 1 个主助理和 4 个专职分身分工干活 |
| **适合谁** | 常用飞书、想要本地常驻助理、不想维护消息队列和向量数据库的个人开发者 |
| **不适合谁** | 多人团队共用一套服务，或要求命令必须在严格隔离的沙箱里执行的场景 |
| **跑起来要什么** | Python 3.11 以上、一个模型 API Key。不用装 Docker，也不用单独装数据库 |

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/12bitsD/nika/main/docs/assets/nika-web-dark.webp">
    <img src="https://raw.githubusercontent.com/12bitsD/nika/main/docs/assets/nika-web-light.webp" alt="Nika 网页工作台：主助理派单给研发分身，并呼叫评测分身只读盲审" width="960">
  </picture>
</p>

## 使用场景

- **分工干活，互相挑刺**：你只管提需求，主助理把写代码、查资料、做评测分给不同分身，还能让另一个分身不看聊天记录、只盯结果盲审挑毛病。
- **在飞书文档评论里直接改稿**：在某段话下评论喊它，它自动读懂前后文，只改对应章节，改完自己再读一遍确认没写坏。
- **一句话深挖方案（许愿模式）**：输入 `/wish` 加上目标，它会多轮并发从多个角度找隐患、独立验证，最后只留性价比最高的改进点。适合深度审查代码仓、长文档或方案，Token 消耗明显更高。
- **定时提醒，平时不刷屏**：到点提醒你；遇到需要你确认的高风险操作时才弹卡片，批注同意或拒绝就能继续。
- **重启不丢事，记忆可撤回**：电脑重启后没跑完的任务可以一键接着跑；长期记忆存在本地文本仓里，每次修改都能回退。

## 和其他工具怎么选

| 对比维度 | 终端编程助手（Claude Code 等） | 多用户机器人框架 | Nika |
| --- | --- | --- | --- |
| **主要入口** | 终端命令行 | 聊天软件里的多人机器人 | 飞书私聊、文档评论、网页 |
| **适合人数** | 单人 | 多人团队 | 单人专用 |
| **状态与记忆** | 以当前代码目录和会话为主 | 通常要自建数据库和向量库 | 本地单文件数据库 + 纯文本记忆仓 |
| **命令隔离** | 默认按操作确认，也可切自动模式 | 视具体实现而定 | 默认直接跑本机命令，无沙箱 |
| **什么时候选它** | 只在终端里写代码，最轻量 | 要服务一整个团队 | 想要一个住在飞书里、数据全在自己手上的私人助理 |

## 安全须知

> [!WARNING]
> **Nika 默认没有命令沙箱。** 它直接用运行 Nika 的系统账号执行命令，可能误删或改坏该账号能访问的文件。请只在你自己的设备上运行，建议使用单独的系统账号，不要把网页端口直接暴露到公网。

| 边界 | 具体行为与建议 |
| --- | --- |
| **命令执行** | 不设命令白名单，也不限制工作目录。分身的文件目录限制只是防误触，不能当成安全隔离 |
| **审批范围** | 只有专用的代码推送等少数工具会弹卡片等你点头；直接通过命令行跑等价操作不会触发审批 |
| **谁能触发** | 只响应飞书白名单里的账号，群聊里其他人的发言会被标为不可信背景。但拥有本机命令权限的助理仍可能被恶意消息或文档里的提示词注入诱导，请勿拉进不可信的群聊，谨慎处理来源不明的文档 |
| **网页登录** | 默认只监听本机地址，登录连续输错 5 次锁定 5 分钟。远程访问优先用 SSH 端口转发，或套一层带 HTTPS 的反向代理 |
| **数据去向** | 聊天记录、日程和长期记忆都保存在本机目录；你发给它的消息、文件和图片会传给你配置的模型服务商 |

## 快速开始

准备环境：Git、Python 3.11 或更高版本、一个兼容 OpenAI 或 Anthropic 接口的模型 API Key。

**第一步：下载代码并安装依赖**

```sh
git clone https://github.com/12bitsD/nika.git
cd nika

# 建议使用虚拟环境，避免污染系统 Python
python3 -m venv .venv
source .venv/bin/activate

# 若 PyPI 尚未收录所需内核版本，先从 Git 标签安装
python -m pip install "git+https://github.com/12bitsD/nextloop.git@v1.3.1"
python -m pip install -e .
```

**第二步：设置网页登录密码、模型与密钥**

```sh
# 交互输入至少 6 位密码（推荐，不会留在终端历史里）
nika auth init

# 写入最小配置（把模型名和上下文长度改成你所用模型的真实参数）
mkdir -p ~/.nika
cat > ~/.nika/config.toml <<'EOF'
# 接入 Anthropic 时，下面三项要一起改：
# protocol = "anthropic"，base_url = "https://api.anthropic.com"，api_key_env = "ANTHROPIC_API_KEY"
[providers.primary]
protocol = "openai"
base_url = "https://api.openai.com/v1"
api_key_env = "OPENAI_API_KEY"

[models.fast]
provider = "primary"
model_id = "gpt-4.1"             # 改成你的模型名
context_window = 128000          # 改成模型的实际上下文长度，聊长了会自动压缩
vision = true                    # 模型不支持识图时改为 false

# 只指定主助理用哪个模型；不写工具列表时默认继承完整的内置工具与技能
[specialists.main]
model = "fast"

# 先只跑本地网页端；之后要接飞书，再改为读取本机命令行工具登录状态
[feishu]
credentials_source = "none"
EOF

# 在子 shell 里以仅本人可读权限（0600）追加写入密钥，不改变当前终端的默认权限
# 注意：重复执行会追加重复行，再次运行前请先打开该文件删掉旧的同名配置
(umask 077; printf 'OPENAI_API_KEY=%s\n' 'sk-替换成你的真实密钥' >> ~/.nika/secrets.env)
```

无桌面的服务器如果不方便交互输密码，可以把密码写进密钥文件再初始化，避免密码出现在命令行参数和终端历史里：

```sh
(umask 077; printf 'NIKA_AUTH_PASSWORD=%s\n' '你的登录密码' >> ~/.nika/secrets.env)
nika auth init
```

**第三步：检查配置并启动**

```sh
nika check
nika serve
```

**第四步：发第一句话试试**

浏览器打开 http://127.0.0.1:8787 登录，先发一句「记住，我喜欢简短直接的汇报，三句话以内说完」，确认它能正常回复。过几分钟空闲后，后台记忆整理会把可复用的偏好写进本地记忆文件（~/.nika/memory/MEMORY.md），打开就能看到。

如果要让它读取或修改某个代码项目，先在输入框发送 `/ws 你的项目路径`（或在配置文件的工作区一节里声明可访问目录），再开始提需求。

部署在云服务器上时，默认只监听本机地址，可在自己电脑上开一条 SSH 端口转发再访问：

```sh
ssh -L 8787:127.0.0.1:8787 用户名@服务器地址
```

## 插件市场与受限兼容层

设置的「插件市场」支持读取 DSH format-1 索引（HTTPS 地址或本地绝对路径），浏览插件并检查兼容性。当前可安装两类高确定性资产：静态 stdio MCP 配置和纯 `SKILL.md` 文档。MCP 会写入 `~/.nika/config.toml` 并加入所选分身白名单，Skill 会安装到 `~/.nika/skills/`。

检查过程不执行插件、npm 安装脚本或 `!!js` 表达式；npm 包需要 HTTPS 下载地址和完整性校验。动态 Host、React UI、Electron 原生接口和无法静态判断的包会明确标为需要原生移植，不会强行转换。安装先经过暂存和用户确认，凭证仍由用户在 `secrets.env` 中单独配置。

## Windows 桌面版

桌面版使用 Electron 嵌入完整的 Nika Runtime 和网页工作台，不单独实现或裁剪功能。它自动启动或连接本机后端，继续读取 `~/.nika` 中的配置、密钥、会话和记忆；关闭窗口时会等待由它启动的后端退出。

先按快速开始创建 `.venv`，再安装 Node.js 22+ 和打包工具：

```powershell
.venv\Scripts\python.exe -m pip install pyinstaller==6.22.3
cd desktop
npm install
```

开发模式使用项目里的 `.venv`：

```powershell
npm start
```

生成自带 Runtime 的 Windows 安装包与便携版，产物位于 `desktop/dist/`：

```powershell
npm run dist
```

## Windows 桌面版
## 接入更多能力

| 能力 | 能干什么 | 需要准备什么 |
| --- | --- | --- |
| **飞书** | 私聊、群话题、文档评论改稿、实时任务卡与审批按钮 | 飞书自建应用凭证，或本机登录飞书命令行工具 |
| **本地 Git Wiki** | 让分身查阅和更新你的知识库，每次修改留 Git 记录 | 一个或多个本地 Git 知识仓 |
| **跨设备执行** | 在办公室电脑、家里 Mac 之间跑命令和传文件（单文件最大 500MB） | 部署配套的 [Device Link](https://github.com/12bitsD/device-link) 服务 |
| **手机通知** | 定时任务结果推送到手机 | 部署配套的 [Pocket](https://github.com/12bitsD/pocket) 服务 |
| **语音转文字** | 把飞书或网页发来的语音自动转成文字 | 在配置文件中开启语音识别并填入对应接口密钥 |

**接入飞书**

1. 在飞书开放平台创建自建应用，添加「机器人」能力，开通读取消息、发送消息、文档读写和卡片回调权限，开启长连接事件订阅，并创建应用版本发布上线。
2. 本机使用：安装并登录飞书命令行工具，然后把配置文件里的飞书一节改为读取本机命令行工具登录状态：

```toml
[feishu]
credentials_source = "lark_cli"
owner_open_id = "ou_你的飞书用户ID"
allowlist = ["ou_你的飞书用户ID"]
```

3. 无桌面的服务器使用：直接把下面三项追加到 ~/.nika/secrets.env。只要检测到应用 ID 和密钥，即使配置文件里没开飞书也会自动启用（除非显式把飞书凭证来源设为禁用），不需要安装命令行工具。

```sh
NIKA_FEISHU_APP_ID=cli_你的应用ID
NIKA_FEISHU_APP_SECRET=你的应用密钥
NIKA_FEISHU_OWNER_OPEN_ID=ou_你的飞书用户ID
```

注意：飞书用户 ID 按应用隔离，同一个账号在不同自建应用下的 ID 不同，可通过飞书命令行工具的用户信息查询，或查看服务启动日志与自检结果拿到正确的 ID。

修改飞书凭证来源或往密钥文件里新增环境变量后，执行热加载命令即可重新读取密钥并重连飞书，不用中断正在跑的任务；如果重连失败会保留原连接并记录日志。也可以直接重启服务进程：

```sh
# 热加载（前台或自启服务通用）
nika reload

# 或者重启 Linux 用户服务
systemctl --user restart nika.service

# 或者重启 macOS 启动服务
launchctl kickstart -k gui/$UID/com.nika.daemon
```

连上之后，在网页设置弹窗里点「飞书连接自检」，即可检查凭证、白名单、消息事件和卡片回调是否正常。

**接入本地 Wiki**

不配知识库不会妨碍分身读取和修改工作区里的代码。如果你有自己的知识库，在配置文件里配上至少一个本地 Git 目录，知识库工具和对应技能就会启用，只配一个仓或用自定义仓名都可以：

```toml
[wiki.work]
root_path = "~/work-wiki"

[wiki.personal]
root_path = "~/personal-wiki"
```

比如只写 [wiki.work] 一节，或者改成 [wiki.notes] 指向自己的笔记目录都能直接用，读取文件时写「仓名:文件路径」即可。注意 `all` 是搜索全部知识库的保留字，不要把某个仓命名为 `all`。

多模型降级、每日花费提醒、后台记忆整理等完整配置项见[配置契约文档](https://github.com/12bitsD/nika/blob/main/docs/architecture/v2-contracts.md)。

## 工作原理与分身

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/12bitsD/nika/main/docs/assets/nika-architecture-dark.svg">
    <img src="https://raw.githubusercontent.com/12bitsD/nika/main/docs/assets/nika-architecture.svg" alt="Nika 四层架构与五个内置分身" width="960">
  </picture>
</p>

Nika 把「管状态」和「动脑推理」拆开：调度、权限和记录由代码与本地单文件数据库保证，推理和工具编排交给 [`nextloop`](https://github.com/12bitsD/nextloop) 引擎。

- **先落库再干活**：收到消息先写进数据库再执行。飞书重复推送同一条消息只处理一次，进程重启或电脑休眠唤醒后，排队中的任务自动继续，中断的任务可一键续跑。
- **角色设定全程不变**：每个分身的角色说明在会话期间一个字不改，既能一直命中模型的前缀缓存省费用，也不会聊着聊着忘了自己的职责。
- **记忆放在纯文本 Git 仓**：空闲时后台自动消化已结束的会话，把经验写进共享记忆或专题笔记，不改写分身的角色设定。每次变更都是一次独立的 Git 提交，随时可撤回。

默认由主助理统一接待和派单，你也可以随时点击飞书卡片按钮或网页顶部的切换条，直接找某个分身对话。五个内置分身的分工如下：

| 分身 | 负责什么 | 默认权限边界 |
| --- | --- | --- |
| **主助理**（main） | 日常问答、日程与知识库、派单分工、发起盲审、管理工具授权 | 轻量查询直接答，重活派出去并验收后再交付 |
| **研发分身**（coder） | 定位问题根因、修改代码、实跑测试验证 | 可读写代码目录和跑命令；专用推送工具需你确认 |
| **研究分身**（doc_research） | 一手资料调研、撰写和修改飞书文档、维护知识库 | 文档写入后强制回读校验 |
| **探索分身**（top_talent） | 做最小实验验证假设、零背景评审方案与代码 | 文件写入工具默认限定在临时目录 |
| **评测分身**（eval） | 设计评测标准、对照执行轨迹做失败归因 | 默认不提供文件写入工具，只读核查 |

## 日常使用与运维

**常用斜杠命令**：

| 命令 | 适用平台 | 作用 |
| --- | --- | --- |
| `/new` | 飞书、网页 | 飞书端归档当前话题并开启新会话；网页端直接新建会话，不归档旧会话 |
| `/stop` | 飞书、网页 | 立即停止当前任务卡上的所有执行与子任务 |
| `/wish <目标>` | 飞书、网页 | 多轮并发探索与独立验证，适合深度审查代码、文档或方案，Token 消耗明显更高 |
| `/agent [分身名]` | 飞书、网页 | 查看或切换当前对话的分身 |
| `/model [别名]` | 飞书、网页 | 查看或切换模型；网页端还能配置降级模型与上下文长度 |
| `/ws [目录]` | 飞书、网页 | 查看或切换当前工作目录 |
| `/rename [名称]` | 仅飞书 | 给当前会话起名（20 字以内）方便按名找回；网页端双击侧栏标题即可改名 |
| `/set-home [off]` | 仅飞书 | 把当前会话设为定时任务和提醒的默认投递口 |
| `/archive` | 飞书、网页 | 归档当前话题（网页端支持一键取消归档） |
| `/help` | 飞书、网页 | 查看完整快捷命令帮助 |

**开机自启与后台常驻**

启用开机自启前，先按 Ctrl+C 停掉前台正在运行的服务，避免两个进程抢同一个端口。

macOS 使用系统自带的启动管理服务，仓库内置了模板（假设代码放在家目录下的 nika 文件夹）：

```sh
# 把模板里的用户名占位符替换成当前用户，并放进 LaunchAgents
mkdir -p ~/.nika/logs ~/Library/LaunchAgents
sed "s/REPLACE_WITH_USER/$USER/g" deploy/com.nika.daemon.plist > ~/Library/LaunchAgents/com.nika.daemon.plist

# 如果之前已经加载过，先卸载再重新加载
launchctl bootout gui/$UID ~/Library/LaunchAgents/com.nika.daemon.plist 2>/dev/null || true
launchctl bootstrap gui/$UID ~/Library/LaunchAgents/com.nika.daemon.plist
```

Linux 使用当前用户的系统服务（模板见 [`deploy/nika.service`](https://github.com/12bitsD/nika/blob/main/deploy/nika.service)，同样假设代码在家目录下的 nika 文件夹）：

```sh
mkdir -p ~/.config/systemd/user
cp deploy/nika.service ~/.config/systemd/user/nika.service
sudo loginctl enable-linger "$USER"
systemctl --user daemon-reload
systemctl --user enable --now nika.service
```

**常用维护命令**

| 命令 | 作用 |
| --- | --- |
| `nika status` | 查看数据库状态、当日 Token 用量和记忆整理进度 |
| `nika reload` | 不重启服务，热加载模型路由、密钥文件、飞书连接、知识库和工具配置 |
| `nika backup --out backup.db --memory-dir ~/.nika/memory` | 在线备份数据库（先做完整性校验）并打包记忆仓 |
| `nika export --out ./traces` | 按分身导出脱敏后的对话记录到指定目录，用于离线评测 |
| `nika recover` | 离线修复中断的任务状态，只改数据库记录 |

对话、日程和长期记忆都集中在 ~/.nika/ 目录里，换电脑或重装时完整拷走这个目录即可迁移。外挂的本地知识库目录和飞书命令行工具的登录配置（~/.lark-cli/config.json）在这个目录之外，需要一并备份。

## 常见问题

**不配飞书，只用网页能跑吗？**
可以。快速开始里的最小配置就是纯网页模式，不连接任何外部聊天软件。

**支持哪些模型？怎么控制 Token 开销？**
支持兼容 OpenAI 接口和 Anthropic 接口的模型，主助理和各分身可以分别配不同模型，也可以配失败自动降级。要统计花费，需要在模型配置里填入每百万 Token 的输入和输出单价，不填单价时花费会显示为 0 美元。每日花费提醒阈值默认 10 美元，超出后只会在服务端日志里记一条警告，不会推送通知，也不会中断正在跑的任务。

**安装依赖时提示找不到 nextloop 1.3.1 怎么办？**
若该内核版本尚未上传到 PyPI，按快速开始第一步，先用 pip 从 GitHub 的对应版本标签安装，再安装本项目即可。

**启动时提示缺少某个工具的后端配置怎么办？**
没配后端（例如没接飞书或跨设备服务）时，对应工具会自动隐藏，不影响其他功能。快速开始里的配置检查命令会列出每个工具被禁用的原因。如果你在配置里手动写死了某个分身的工具列表，缺后端时启动会直接报错并指出缺哪项配置。

**默认端口被占用了怎么改？**
在配置文件的运行配置一节里修改端口，或启动时用命令行参数临时指定：

```sh
nika serve --port 9000
```

**怎么彻底清空所有数据？**
如果开过开机自启，先停用并卸载对应的启动服务（否则它每隔几秒会自动重启并重新创建目录），再停掉前台进程，删除 ~/.nika/ 目录。外挂的本地知识库和飞书命令行工具的登录配置位于其他目录，按需一并清理。

## 参与贡献

欢迎提交 Issue 和 Pull Request。修改代码请附上对应的回归测试，并确保本地检查通过。

```sh
# 在虚拟环境中安装开发检查工具
python -m pip install ruff mypy pytest pytest-asyncio

# 完整检查脚本依赖作者的 bits 风格检查器（未公开提供下载）
# 如果你本地装有 bits，确保它在 PATH 中，或通过 BITS_BIN 指定路径后运行：
./scripts/verify.sh

# 没有 bits 的外部贡献者，可直接运行代码规范检查、严格类型检查、单元测试与泄露扫描：
ruff check src tests scripts
mypy src tests scripts
pytest
python scripts/check_hygiene.py

# 真实模型端到端评测（依次跑第 0 到第 4 阶段，不打假桩，会真实消耗 API 额度）
python scripts/eval.py --stage 4
```

**公开仓库红线**：禁止提交真实密钥、私有知识库内容、会话轨迹、内网地址或个人账号 ID。检查脚本最后一步会自动扫描敏感信息。

## 文档与许可

- **产品目标与设计取舍**：[VISION.md](https://github.com/12bitsD/nika/blob/main/VISION.md)
- **配置项、数据库与安全契约**：[v2-contracts.md](https://github.com/12bitsD/nika/blob/main/docs/architecture/v2-contracts.md)
- **领域术语表**：[CONTEXT.md](https://github.com/12bitsD/nika/blob/main/CONTEXT.md)
- **工具压缩与按需加载决策**：[架构决策记录 0003](https://github.com/12bitsD/nika/blob/main/docs/adr/0003-tool-compaction-disclosure.md)

本项目基于 [MIT 协议](https://github.com/12bitsD/nika/blob/main/LICENSE)开源。目前处于个人自用打磨阶段（v0.2.0），配置项可能随版本调整。
