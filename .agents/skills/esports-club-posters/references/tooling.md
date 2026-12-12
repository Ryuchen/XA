# 执行与续作

## 依赖

参照[环境准备](../../../README.md)选择 Node。渲染和打包都需要 Sharp。脚本从 Node 安装目录或脚本目录解析依赖，也接受 `--modules`。

macOS 使用 Swift 与 CoreText 读取 `~/Library/Fonts/MiSans/MiSans-{Regular,Bold}.ttf`，Windows 通过 PowerShell 和 System.Drawing 使用已安装的 MiSans。缺字体时先核对安装，避免无提示地改变版面。已有转曲 SVG 可跨平台使用。

## 命令

`--target` 取 `cover`/`ad`/`price`/`all`，用于 `init` 与 `layout`；`render` 与 `package` 跟随 `layout.json`，无需重复指定。`price` 用 `--platform desktop|mobile` 与 `--mode absolute|secret`（绝密/机密，也可写中文）收窄到单张。

```powershell
& '<Node绝对路径>' '<技能目录>/scripts/workflow.mjs' init --project '<新项目目录>' --target 'price' --platform 'desktop' --mode 'absolute'
& '<Node绝对路径>' '<技能目录>/scripts/workflow.mjs' layout --project '<项目目录>' --target 'price' --platform 'desktop' --mode 'absolute'
& '<Node绝对路径>' '<技能目录>/scripts/workflow.mjs' render --project '<项目目录>' --modules '<Node包目录>'
& '<Node绝对路径>' '<技能目录>/scripts/workflow.mjs' package --project '<项目目录>' --revision 'r2'
```

`layout` 只构建目标页与其字串，`init` 只复制该目标底图；`render` 与 `package` 跟随 `layout.json`，不会顺带生成其他页。`--only` 用于在多页布局内再收窄。

## 尺寸与格式

`render`/`package` 接受 `--size web|hd|print`（输出宽度 1080/1600/3200，默认 print）、`--width N`、`--height N`、`--scale 0.5`、`--format webp|png`（默认 webp）、`--quality N`（默认 88）。高度按底图原生比例计算；同时给定宽高且比例不符时拒绝导出，提示先换该比例的底图。导出宽超过底图原生宽时告警，应重新生成而非放大。

尺寸、格式与质量都进入页面指纹：改动后自动重导出，并删除同一页的旧格式文件。`--force` 会清空字形缓存并重新转曲，仅在本机字体变化时使用。

`--force` 仅用于确实需要重导出，例如本机字体发生变化；普通改价无需强制。新增字串只转曲一次。输出缓存指纹覆盖版面、底图和渲染器版本；已写入的文字边界用于检查长数字/单位是否挤占图标。

## 打包与续作

macOS 使用系统 `zip`，Windows 使用 `pack.ps1`。压缩包包含当前清单中的页面、查看页、源数据、背景与源脚本。缓存不进入压缩包。Linux 没有本机转曲脚本，缺字形时改在 macOS 或 Windows 渲染。

`package` 会按指纹补齐遗漏的改变页面，未变页面直接复用，以免只改完整版却漏掉广告。若本机需要 `--modules`，打包命令也传入该参数。

`layout` 根据项目 `content.json` 调用项目自己的适配器，保存布局；`render` 不隐式覆盖该布局。每次只改文字时先改内容再 layout；手工改布局后直接 render。长期布局改动同时改项目适配器，避免下一次生成回退。

## 项目结构

```text
content.json              唯一业务数据源，附本轮来源与核对记录
campaign-state.json       阶段、确认依据、contentVerified、当前版本
layout-adapter.mjs        可修改的当前玩法适配器
layout.json               渲染计划（文字请求、元素、画布与输出尺寸）
assets/backgrounds/      生成原始底图
source/                   本机转曲脚本，留作重建依据
.cache/                   字体路径和页面指纹；不要作为用户成品重复打包
output/raster/            位图成品（默认 WebP，可 --format png）
output/svg-outlined/      标题/正文/数字转为矢量路径
output/svg-editable/      正文/数字为文字对象，标题为轮廓
output/manifest.json      页面索引、格式与真实原生/输出尺寸
review/                   页面预览（WebP）和文字边界
review/index.html         本地查看与下载页
campaign-<revision>.zip   成品、源数据与必要源文件
```

程序不发布到外部平台。打包只包含当前海报需要的输入、成品和查看页，不递归打包整个工作区。旧版本压缩包保留；不要把大尺寸 PNG 复制进技能作为每次必读资料。

## 最少操作的常见续作

- 只做封面：`--target cover`，不录入也不校验价目数据，只复制 `cover.png`。
- 改某档价格：改 `content.json` 对应值 → `layout --target price --platform … --mode …` → render → 查看改动行 → package。广告页引用同一档数据时，另跑 `--target ad`，不要为改一档重出全套。
- 只改机密两张：`--target price --mode secret`，得到端游与手游各一张。
- 所有 r/w 放大：改项目适配器的单位字号及固定列位置 → 按目标分别 layout/render → 检查最长数字行；广告四卡只在 `--target ad` 时核对。
- 新玩法共用旧画风：先提取内容并确认信息块数量；复用适合的角色，必要时只生成新情景或新底图；保存用户本轮确认后进入文字阶段。

`layout-material.mjs` 是物资参考适配器，不是业务数据库。其补偿、优惠和标题应全部从内容文件读取；新活动无需在脚本中搜改历史价格。
