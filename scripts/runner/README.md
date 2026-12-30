# 任务运行器

你写任务清单，它派给这个仓库里的角色去做，控制花费，验收后写成报告。
底层是 [OpenCode](https://opencode.ai/)，用你自己的 Anthropic API key。

## 准备

1. 装好 git、Python 3.10 以上和 OpenCode 2.x（在 2.7.0 上测试过）：

   ```bash
   npm install -g @opencode/cli
   ```

2. 如果要用会员每月附带的 API 额度：在 claude.ai 的 Settings > Billing > API credits 里关联一个
   Console 组织，再从**这个组织**里新建一个 API key。这个组织不要充值，也不要开自动充值，
   这样额度用完就会停，不会多扣钱。规则见
   [官方说明](https://support.claude.com/en/articles/17154008-monthly-api-credits-for-max-ultra-and-team-plans)。

3. 把 key 放进环境变量 `ANTHROPIC_API_KEY`。运行器不会把它写进任何文件。

## 使用

```bash
python3 scripts/runner/run.py              # 第一次：只建好文件夹和示例任务，不花钱
python3 scripts/runner/run.py              # 之后：做下一个到期的任务
python3 scripts/runner/run.py --all        # 做完所有到期的任务
python3 scripts/runner/run.py --task 名字   # 现在就做这一个，不管是否到期
python3 scripts/runner/run.py status       # 本周期花了多少、做了什么
```

**先只跑一次示例任务**，然后到 Claude Console 看扣的是不是每月额度。官方规则没有点名第三方工具，
所以确认之前不要打开定时。

## 写任务

在 `~/.agency-runner/tasks/` 里放一个 `.md` 文件，文件名就是任务名：

```
---
role: Code Reviewer          # 仓库里的角色名
project: ~/code/my-app       # 要是 git 项目
mode: report                 # report 只写报告；edit 可以改代码
every: week                  # once / week / month
max_usd: 5                   # 这个任务最多花多少美元
allow: ["npm ci", "npm test"]  # 只有 edit 模式有效
model: anthropic/模型名       # 可以不写，不写就用 config.json 里的
---
检查最近一周的改动，列出最值得修的三个问题。
```

- 它在项目的**临时副本**里干活，只看得到已经提交的内容。
- `report` 模式不能改文件，也不能运行命令。最近的提交会另外整理给它看。
- `edit` 模式的改动放在新分支 `agency/任务名-日期-时间`，不合并也不推送，由你决定。
- `allow` 里的命令必须一字不差才能运行。副本里没有 `node_modules` 之类的文件，所以通常要先允许安装命令。
- 报告在 `~/.agency-runner/reports/`。验收没通过，或到上限提前停下的，会标记"需要你看"，不会自动重跑。
  中途出错但已经花了钱的也一样，免得每天重复付费；想重做就用 `--task`。

## 设置

`~/.agency-runner/config.json`：

| 项 | 意思 |
|---|---|
| `monthly_usd` | 每个周期最多花多少，默认 200 |
| `period_start_day` | 周期从每月几号开始。请改成你会员的扣费日，额度在那天作废并重发 |
| `model` | 留空就用最新的 Opus。也可以写明，格式是 `anthropic/模型名` |
| `max_minutes` | 每次调用最长多少分钟，默认 60。答案写完后，如果还有命令留在后台，最多再等 10 分钟 |

## 在 VPS 上定时运行

以 Linux 为例。用一个没有 root 权限、也没有存放其他重要密钥的单独账号：

```bash
sudo adduser --disabled-password --gecos "" agent
sudo -iu agent
git clone https://github.com/NNNCODE/agency-agents ~/agency-agents
git clone 你的项目地址 ~/code/my-app      # 私有项目建议用只读的 deploy key
```

把 key 放进只有这个账号能读的文件 `~/.agency-env`：

```bash
umask 077
nano ~/.agency-env
```

```
export ANTHROPIC_API_KEY=你的key
export PATH="$PATH:这里填 opencode 所在的文件夹"
```

`command -v opencode` 可以查到它在哪个文件夹。cron 不读你平时的设置，所以这一行不能省。

手动跑通、也确认扣的是额度之后，用 `crontab -e` 加一行，每天凌晨 3:17 更新代码并做完到期的任务：

```
17 3 * * * . ~/.agency-env; git -C ~/code/my-app pull -q --ff-only; python3 ~/agency-agents/scripts/runner/run.py --all >> ~/.agency-runner/log.txt 2>&1
```

## 看它干活

`console.mjs` 在浏览器里打开 OpenCode 自带的界面。有任务时是直播，可以追加要求或者叫停；没有任务时显示以前做完的任务。
换阶段、换任务时网页会自己跟上。需要 Node 20 以上：

```bash
node scripts/runner/console.mjs
```

任务在 VPS 上跑的话，把 `console.mjs` 复制到自己的电脑，在它旁边放一个 `connection.json`，写明怎么连过去：

```json
{
  "ssh": ["-i", "钥匙文件", "用户@你的VPS"],
  "watch": "python3 agency-agents/scripts/runner/watch.py --follow"
}
```

- `watch` 那条命令要用运行任务的系统账号来执行。
- 网页只对这台电脑、这次打开的浏览器开放。不要把端口开到公网：能打开直播的人，就能指挥这个 agent。
- 看的时候要开着 `console.mjs`，关掉就断开，不影响任务。
- 做完的任务存在 `~/.agency-runner/history/`，只能看，不能接着问，因为那里没有 API key。它包含 agent 读过的代码，
  不需要时可以整个删掉。
- OpenCode 自带的免费模型是关掉的，免得在网页里误选，把代码发给别家。

不用 `console.mjs` 也行：`python3 scripts/runner/watch.py 4096` 会打印直播的端口，和一个五分钟内只能用一次的链接。

## 直接和它聊

`watch.py --chat 文件夹` 打开的是同一个网页，但可以直接对话：它在这个文件夹里改代码、跑命令，不经过任务清单。
给它一份单独的项目副本，不要给正在用的那份。`connection.json` 这样写：

```json
{
  "port": 4097,
  "ssh": ["-i", "钥匙文件", "用户@你的VPS"],
  "before": ["git", "-C", "电脑上的项目", "push", "-q", "用户@你的VPS:chat/my-app", "+HEAD:refs/heads/pc"],
  "watch": ". ~/.agency-env; exec python3 agency-agents/scripts/runner/watch.py --chat chat/my-app"
}
```

几个网页可以合成一个图标：把每个的连接设置各存成一个文件，端口不能相同，在 `home.mjs` 旁边写 `pages.json`，再运行
`node home.mjs`。它打开一个首页，点按钮进对应的网页，每次点都会先跑一遍 `before`：

```json
[{"name": "my-app", "note": "聊代码、审代码", "connection": "my-app.json"},
 {"name": "自动任务", "note": "看它在做什么", "connection": "connection.json"}]
```

- 想让它审代码，说“审一下”就行，怎么审写在规矩里。
- `before` 可以不写。这里是每次打开时把电脑上已提交的代码送到副本的 `pc` 分支。
- 每次对话都会带上 [chat-rules.md](chat-rules.md) 里的规矩：先读项目的 CLAUDE.md、每件事一个新分支、跑检查、不上线。
- **没有花费上限**，也不记进账本，也没有第二个 agent 验收。花了多少看网页右上角。
- 它读不到 `.env`，文件工具出不了这个文件夹，命令里拿不到 API key。但命令本身没有限制，
  所以运行它的系统账号不能有管理员权限，也不能碰线上的东西。

## 要知道的限制

- **这不是真正的沙盒。** 允许 `npm test`，就等于允许运行它改过的代码。只给它你信任的项目。
- 花费按 OpenCode 的标价计算，以 Console 为准。再做一步就会超出上限时，它会提前停下；
  那一步的请求可能已经发出，所以仍可能超出一步的钱。
- `.env`、`.envrc`、`*.env` 和指向项目外的链接不会给它看，但写死在代码里、或留在提交历史里的密钥它看得到。
- `allow` 里的命令拿不到 API key，但它们和运行器是同一个系统账号，恶意代码仍有办法拿到。
- 只在 Linux 上测试过。macOS 应该可以用，但如果运行器被强行杀掉，OpenCode 可能还会继续跑一会儿。
  Windows 请在 WSL 里运行。

## 测试

```bash
python3 scripts/runner/test_run.py        # 几秒，不需要 OpenCode
python3 scripts/runner/test_opencode.py   # 约一分半，用真的 OpenCode 和假的模型，不花钱
```
