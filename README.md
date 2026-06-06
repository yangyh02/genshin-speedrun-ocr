# 原神竞速视频面板 OCR

自动从 B站 搜索"幽境危战"竞速视频，下载 1080p，OCR 识别每个角色的等级、武器、圣遗物、属性面板和命座，输出 JSON 文件。

## 一、安装

### 1. 创建 Python 环境

```bash
conda create -n bili python=3.12 -y
conda activate bili
```

### 2. 安装依赖

```bash
pip install rapidocr-onnxruntime python-Levenshtein bilibili-api-python opencv-python pillow numpy requests
```

验证是否装好：

```bash
python -c "from rapidocr_onnxruntime import RapidOCR; print('OK')"
```

### 3. 准备 ffmpeg

下载 ffmpeg.exe，放到项目目录下 `tools/BBDown/ffmpeg.exe`。

如果 ffmpeg 已经在系统 PATH 里可以跳过这一步。

---

## 二、设置 B站 Cookie（下载 1080p 必需）

> 不设置 Cookie 只能下载 480p 画质，OCR 识别率会下降。

### 获取 Cookie

1. 用 Chrome/Edge 打开 [bilibili.com](https://www.bilibili.com) 并登录
2. 按 `F12` 打开开发者工具
3. 点击顶部 `Application`（应用程序）标签
4. 左侧找到 `Storage` → `Cookies` → `https://www.bilibili.com`
5. 在右侧列表中找到 `SESSDATA` 和 `bili_jct`，双击复制它们的 `Value`

### 设置环境变量

**Windows（CMD）：**
```cmd
set BILI_SESSDATA=粘贴SESSDATA的值
set BILI_BILI_JCT=粘贴bili_jct的值
```

> 永久生效：把这两行加到"系统环境变量"里（Win+S 搜索"环境变量"）。

**macOS / Linux：**
```bash
export BILI_SESSDATA=粘贴SESSDATA的值
export BILI_BILI_JCT=粘贴bili_jct的值
```

> 永久生效：把这两行加到 `~/.bashrc` 或 `~/.zshrc`。

---

## 三、使用

### 全自动：搜索 → 下载 → 分析

```bash
# 激活环境
conda activate bili

# 默认搜索"幽境危战"
python main.py
```

### 修改搜索关键词

```bash
python main.py --keywords 幽境危战 深渊
```

`--keywords` 后面可以跟多个关键词，空格分隔，每个关键词分别搜索。

### 限制下载数量

```bash
# 每个关键词只下载前 5 个视频
python main.py --count 5
```

### 限制发布时间

```bash
# 只搜 2026 年 6 月 1 日之后发布的视频
python main.py --time-start 2026-06-01
```

### 只下载不分析

用 `pipeline.py`，不会自动 OCR：

```bash
python pipeline.py --keywords 幽境危战 --count 3
```

### 单独分析已下载的视频

```bash
python -c "from frame_ocr import process_video; process_video('videos/BVxxxx.m4s')"
```

### 批量分析

```bash
python ocr_batch.py                    # 分析 ./frames/ 下所有视频
python ocr_batch.py --bvid BVxxxx      # 分析指定视频
```

---

## 四、参数速查

| 参数 | 默认值 | 说明 |
|---|---|---|
| `--keywords` | 幽境危战 | 搜索关键词，空格分隔多个 |
| `--count` | 0 | 每个关键词最多下载几个（0=不限） |
| `--quality` | 80 | 画质：80=1080p, 64=720p, 32=480p |
| `--max-duration` | 180 | 跳过超过 N 秒的视频 |
| `--tail-seconds` | 45 | 面板在视频末尾 N 秒内搜索 |
| `--time-start` | 2026-05-24 | 发布时间起点 (YYYY-MM-DD) |
| `--time-end` | 空 | 发布时间终点（空=不限） |
| `--output-dir` | ./videos | 视频下载目录 |

---

## 五、输出说明

每个视频生成 `output/BVxxxx.json`，内容示例：

```json
{
  "bvid": "BV1N97S6wEV8",
  "uid": "123147954",
  "characters": [
    {
      "name": "玛薇卡",
      "rarity": 5,
      "level": 90,
      "weapon": "焚曜千阳",
      "refinement": 1,
      "artifact_set": "黑曜秘典",
      "constellation": 0,
      "constellation_name": "夜主的授记",
      "stats": {
        "hp": { "白值": 12552, "绿值": 5019 },
        "atk": { "白值": 1099, "绿值": 558 },
        "def": { "白值": 792, "绿值": 57 },
        "em": 324.0,
        "crit_rate": 57.2,
        "crit_dmg": 235.3,
        "er": 110.4
      }
    }
  ]
}
```

| 字段 | 说明 |
|---|---|
| `rarity` | 5=五星, 4=四星 |
| `level` | 角色等级，未展示时默认 90 |
| `weapon` / `refinement` | 武器名 / 精炼等级(1-5) |
| `artifact_set` | 圣遗物套装名 |
| `constellation` | 命座数(0-6) |
| `stats` | HP/ATK/DEF 白值+绿值，EM/CR/CD/ER |
| `uid` | B站用户 UID |

---

## 六、常见问题

**Q: 下载报错 "无法获取下载地址"**
A: Cookie 过期了，重新获取 SESSDATA 和 bili_jct。

**Q: 识别不到角色面板**
A: 面板可能在视频开头不在末尾，程序会自动搜索头尾两端。如果两端都没有说明该视频没展示面板。

**Q: OCR 太慢**
A: RapidOCR 每帧约 1 秒，一个视频分析约 3-5 分钟。可以换 PaddleOCR GPU 版加速。

**Q: 输出中文乱码**
A: Windows 终端需用 `chcp 65001` 切换到 UTF-8。

---

## 七、项目文件

| 文件 | 作用 |
|---|---|
| `main.py` | 全流程入口 |
| `frame_ocr.py` | 面板定位 + 五层 OCR + 命座识别 |
| `bilibili_crawler.py` | B站搜索 + 下载 |
| `text_analyzer.py` | 标题文本预筛选 |
| `frame_extractor.py` | 视频帧提取 |
| `pipeline.py` | 搜索→筛选→下载→帧提取 |
| `ocr_batch.py` | 批量 OCR |
| `genshin_data.json` | 角色/武器名数据 |
| `character.json` | 角色星级/元素/武器类型 |
| `artifact.json` | 圣遗物名 |
| `avatar_constellation_skill_names.json` | 命座名/技能名 |
