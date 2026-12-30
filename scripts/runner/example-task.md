---
role: Technical Writer    # 仓库里的角色名
project: {repo}           # 在哪个项目里干活，要是 git 项目
mode: report              # report 只写报告；edit 可以改代码
every: once               # once / week / month
max_usd: 1                # 这个任务最多花多少美元
---
检查 integrations/opencode/README.md 里写的步骤，跟 scripts/convert.sh、scripts/install.sh 里 OpenCode 相关部分的实际行为是否一致。
只看这三个文件。列出最多三处会让用户照着做却失败的地方，写明文件、行号和应该怎么改。没有把握的不要列，没有问题就直说。
