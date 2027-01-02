# BBPCPacker

Baldi's Basics Plus 汉化包（BBPC）的自动化更新检查与打包工具，基于 Python 与 GitHub Actions 实现。

- 按 [versions.json](versions.json) 从 GitHub Releases / GameBanana 下载组件，自动构建 `MINI`、`FULL`、`MOD` 三种发布包
- 每天定时检查上游组件是否有新版本，自动创建更新 PR（附带更新日志与文件差异）
- 自动检查 Git 子模块（`TranslationFiles`）更新，有更新时直接提交并推送到 `main`

## GitHub Actions 工作流

### 1. Pack and Release（手动构建并发布）

工作流文件：[.github/workflows/pack-release.yml](.github/workflows/pack-release.yml)

仅支持手动触发（`workflow_dispatch`），在 Actions 页面填写：

| 输入 | 必填 | 说明 |
| --- | --- | --- |
| `game_version` | 是 | 目标游戏版本，默认 `0.14.x` |
| `pack_version` | 是 | 汉化包版本，例如 `1.18.9` |
| `update_log` | 否 | 更新日志（网页为单行输入，换行请写字面量 `\n`） |
| `update_log_file` | 否 | 仓库内更新日志文件路径（如 `changelog.md`），填写后优先于 `update_log` |

执行流程：

1. 检出仓库并拉取 `TranslationFiles` 子模块
2. 生成更新日志（留空时默认 `- 更新至 v<pack_version>`），同时用于 `readme.txt` 和 Release 正文
3. 运行 `./build.sh --game-version ... --pack-version ... --update-log-file update_log.txt --clean-tmp`
4. 创建 tag 为 `v<pack_version>`、标题为 `BB+ <game_version> v<pack_version>` 的 Release
5. 上传三个压缩包，并把更新日志写入 Release 正文（body）

产物命名：

```text
BB+ <game_version> v<pack_version> [MINI].zip
BB+ <game_version> v<pack_version> [FULL].zip
BB+ <game_version> v<pack_version> [MOD].zip
```

> 说明：
> - 三种包的区别：`MINI` 仅包含基础安装器/卸载器、基础资源以及 `BBDevAPI`、`BBPC`、各平台 `BepInEx` 组件；`FULL` 在 `MINI` 基础上加入 `pack/` 下其余附加组件；`MOD` 是 `MOD/` 目录的纯模组包
> - 对应 tag 的 Release 已存在时工作流会报错退出，请更换 `pack_version` 或先删除旧 Release
> - 网页单行输入框写不了长多行日志，长日志建议提交到仓库文件并使用 `update_log_file`

### 2. Scheduled Component Update Check（定时检查组件更新）

工作流文件：[.github/workflows/scheduled-update-check.yml](.github/workflows/scheduled-update-check.yml)

- 触发方式：每天 `00:00 UTC`（北京时间 08:00）定时运行；也支持手动触发，可选输入 `only`（组件名 / repo / gb_id，仅检查指定组件，调试用）
- 所需权限：`contents: write`、`pull-requests: write`
- 需要在仓库设置中开启：**Settings → Actions → General → Workflow permissions → Allow GitHub Actions to create and approve pull requests**

执行逻辑：

1. **submodule 自动更新**：检查 `.gitmodules` 中的子模块（`TranslationFiles`）远端是否有新提交；若有则更新 gitlink，提交 `chore: update submodules (TranslationFiles)` 并**直接推送到 `main`**（仅在 `main` 分支运行时生效）
2. **组件更新检查**：
   - GitHub 组件取最新正式 Release（忽略 draft / prerelease）的 tag
   - GameBanana 组件取最新上传文件的 `_sVersion`
   - 与 [versions.json](versions.json) 中当前 `version` 按数字版本号比较；没有新版本则跳过
   - 有新版本的组件会下载旧版本与新版本文件进行差异比较：`is_zipped: true` 的压缩包会解压（支持剥离 `layers` 层目录）后逐个比较内部文件；文本文件生成 unified diff，二进制/非文本修改、新增、删除文件只列出路径与状态；压缩包改名本身不计入内容差异，只比较压缩包内的相对路径（多压缩包组件用新压缩包名作分组前缀）
   - 只修改该组件在 `versions.json` 中的 `version` 和变更后的 `files` 文件名键，保持其余 JSON 格式不变
   - 为每个有新版本的组件单独创建分支 `update/<组件slug>-<新版本>` 并提交，然后通过 `gh pr create` 创建 PR；远端已有同名分支时跳过，避免重复 PR

PR 格式：

- 标题：`<组件名> 从 <旧版本> 更新到 <新版本>`
- 正文：
  - 顶部保留当前版本、最新版本与来源信息
  - `<details>` 折叠的「📝 更新日志」：
    - GitHub 组件使用 Release 正文
    - GameBanana 组件通过 `https://gamebanana.com/apiv11/Mod/{gb_id}/Updates?_nPage=1&_nPerpage=50` 获取真实更新记录，匹配版本号在 `(旧版本, 新版本]` 区间的条目，输出标题、版本、发布日期、原文链接、正文以及按 Bugfix / Addition / Improvement / Tweak / Removal / Adjustment 分类的 changelog；取不到时回退到文件 `_sDescription`
  - `<details>` 折叠的「🗂️ 文件差异」：列出新增 / 删除 / 二进制修改路径，以及文本文件的 unified diff（带 `+` / `-` 标记）；没有任何差异时省略该区块

## 本地构建（Linux / WSL）

### 环境要求

- Linux（Ubuntu / Debian 等）或 WSL
- `bash`、`python3`（使用标准库，无额外 pip 依赖）
- `curl`（下载优先使用；没有时自动回退到 Python `urllib`）
- 可选：`7z` / `7zz`；如果系统没有且缺少 `py7zr`，`build.sh` 会自动在 `.build-tools/venv` 创建局部虚拟环境并安装 `py7zr`
- 可访问 GitHub 与 GameBanana 的网络；建议提供 `GITHUB_TOKEN` 避免 GitHub API 限流（遇到 403/429 时脚本也会自动回退到 Release 直链下载）

### 快速开始

```bash
git clone --recurse-submodules https://github.com/Aruvelut-123/BBPCPacker.git
cd BBPCPacker
chmod +x build.sh

./build.sh \
  --game-version 0.14.x \
  --pack-version 1.18.9 \
  --update-log "- 更新至 1.18.9"
```

如果克隆时没有拉取子模块，请先执行：

```bash
git submodule update --init --recursive
```

建议把仓库复制到独立测试目录后再跑构建，避免下载缓存、中间文件和生成的压缩包污染主工作区。产物默认输出到仓库根目录，也可以用 `--output-dir` 指定目录。

### 构建流程

1. 读取 `versions.json`，从 GitHub Releases / GameBanana 下载文件到 `tmp/`（已存在且大小一致的缓存会自动复用），按配置解压或复制到目标目录
2. 将 `TranslationFiles/MOD` 与 `TranslationFiles/pack` 合并覆盖到 `MOD/` 和 `pack/`
3. 以 `versions.json` 为基准更新 `pack/items.json` 中各组件版本号（核心组件版本使用 `--pack-version`）
4. 更新 6 份 `BBPC_Subtitles.json` 中的 `BBPC_Menu_ModInfo`，以及 `pack/readme.txt`、`MOD/readme.txt` 的版本号和更新日志
5. 写入临时 `metadata.json`（`version` 为 `--pack-version`）并打包生成 `MINI` / `FULL` / `MOD` 压缩包

### build.sh / build.py 参数

`build.sh` 参数与 `build.py` 完全一致：

| 参数 | 默认值 | 说明 |
| --- | --- | --- |
| `--game-version` | `GAME_VERSION` 环境变量或交互输入 | 目标游戏版本，例如 `0.14.x` |
| `--pack-version` | `PACK_VERSION` 环境变量或交互输入 | 汉化包版本，例如 `1.18.9` |
| `--update-log` | `UPDATE_LOG` 环境变量 | 更新日志文本 |
| `--update-log-file FILE` | 无 | 从指定文件读取更新日志 |
| `--versions-file FILE` | `versions.json` | 组件版本清单文件 |
| `--tmp-dir DIR` | `tmp/` | 下载缓存目录 |
| `--output-dir DIR` | 仓库根目录 | 压缩包输出目录 |
| `--github-token TOKEN` | `GITHUB_TOKEN` / `GH_TOKEN` | GitHub Token |
| `--force-download` | 关 | 忽略缓存重新下载全部文件 |
| `--skip-download` | 关 | 跳过下载与解压部署步骤 |
| `--skip-translations` | 关 | 跳过合并 `TranslationFiles` |
| `--skip-content-update` | 关 | 不修改语言文件、readme 的版本号与更新日志 |
| `--clean-tmp` | 关 | 打包完成后清理 `tmp/` 下载目录 |

## 本地运行更新检查（check_updates.py）

`check_updates.py` 实现了定时工作流的全部逻辑，也可以在本机运行调试：

```bash
# 只检查并打印 PR 报告，不操作 git、不推送、不创建 PR（也会跳过 submodule 自动推送）
python3 check_updates.py --dry-run --only "ModdedModesAPI"

# 把生成的 PR 正文保存到指定目录
python3 check_updates.py --dry-run --only "ModdedModesAPI" --report-dir reports

# 完整运行（需要已认证的 gh CLI、写入权限和仓库 PR 权限）
GITHUB_TOKEN=xxx GH_TOKEN=xxx python3 check_updates.py

# 只推送组件分支但不创建 PR（调试用）
python3 check_updates.py --skip-pr --only "Carnival Pack"
```

环境要求：`python3`、`git`、`gh` CLI（仅创建 PR 时需要）；需要访问 GitHub 与 GameBanana。`GH_TOKEN` 或 `GITHUB_TOKEN` 用于调用 GitHub API 与 `gh pr create`。

| 参数 | 说明 |
| --- | --- |
| `--versions-file FILE` | 指定 `versions.json` 路径 |
| `--only VALUE` | 只检查名称 / repo / gb_id 匹配的单个组件（同时会跳过 submodule 自动更新） |
| `--dry-run` | 只检查并输出报告，不修改 git、不推送、不创建 PR（同时跳过 submodule 自动更新） |
| `--skip-pr` | 正常提交并推送组件分支，但不执行 `gh pr create` |
| `--skip-submodules` | 跳过 submodule 检查与自动推送 `main` |
| `--report-dir DIR` | 将生成的 PR 正文 markdown 保存到该目录 |
| `--github-token TOKEN` | GitHub Token，默认读取 `GITHUB_TOKEN` / `GH_TOKEN` |

## versions.json 格式

`versions.json` 是构建与更新检查共用的组件清单：

```json
{
    "items": [
        {
            "name": "Universal Installer",
            "repo": "Aruvelut-123/Universal_Installer",
            "version": "3.2.1",
            "is_zipped": false,
            "files": {
                "main.exe": [".\\main.exe"],
                "uninstall-linux-x86.bin": [".\\pack\\uninstall-linux-x86.bin"]
            }
        },
        {
            "name": "Micro Events!",
            "gb_id": 634459,
            "version": "2.3",
            "is_zipped": true,
            "layers": 2,
            "files": {
                "microeventsminiupdate2.zip": [".\\pack\\MicroEvents\\"]
            }
        }
    ]
}
```

| 字段 | 说明 |
| --- | --- |
| `name` | 组件显示名称，用于日志、PR 标题与分支名 |
| `repo` | GitHub 仓库 `owner/repo`，与 `gb_id` 二选一；`version` 对应 Release tag（自动兼容 `v` 前缀） |
| `gb_id` | GameBanana Mod ID，与 `repo` 二选一；`version` 对应文件 `_sVersion` |
| `version` | 当前锁定的组件版本；更新 PR 会修改该字段 |
| `is_zipped` | 下载后是否需要解压：`true` 解压到目标目录，`false` 直接复制文件 |
| `layers` | 解压时需要剥离的顶层目录层数，默认 `0`（例如压缩包多包了一层目录时设为 `1` 或 `2`） |
| `files` | 下载文件名到目标路径列表的映射；路径为相对仓库根目录，兼容 Windows 风格 `.\` 写法 |

> 更新检查只自动更新 `version` 与 `files` 的文件名键；如果上游改变了打包结构（例如新增/减少顶层目录导致 `layers` 需要变化），请人工确认后再合并 PR。

## 目录结构

```text
BBPCPacker/
├─ .github/workflows/
│  ├─ pack-release.yml             # 手动构建并发布 Release
│  └─ scheduled-update-check.yml   # 每日检查组件与 submodule 更新
├─ pack/                           # 安装包基础资源与组件目录
│  ├─ items.json                   # 安装器组件清单（版本号构建时按 versions.json 更新）
│  ├─ readme.txt                   # 包内说明（版本与更新日志会被自动更新）
│  ├─ header.png / left.png / icon.ico / LICENSE
│  └─ <组件目录>/                   # BBDevAPI、BBPC、BepInEx、各模组等
├─ MOD/                            # 纯模组包内容（含 readme.txt）
├─ TranslationFiles/               # 翻译文件子模块（BBPTranslations）
├─ versions.json                   # 上游组件版本与文件映射
├─ metadata.json                   # 安装器基础元数据模板
├─ build.sh                        # Linux / WSL 构建入口脚本
├─ build.py                        # 构建主脚本
├─ check_updates.py                # 更新检查与自动 PR 脚本
└─ README.md
```

## 注意事项

- 克隆后记得初始化子模块：`git submodule update --init --recursive`
- 构建产生的 `tmp/`、压缩包和修改后的 `pack/`、`MOD/` 文件都留在本地/构建环境，Actions 发布工作流不会自动提交这些改动
- 定时更新工作流中用 `GITHUB_TOKEN` 推送分支和创建 PR；如果仓库未开启允许 Actions 创建 PR 的设置，会提示 `GitHub Actions is not permitted to create or approve pull requests`
- 许可证信息见 [LICENSE](LICENSE) 与 [pack/LICENSE](pack/LICENSE)
